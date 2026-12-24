#!/usr/bin/env python3
"""Owned worker allocations. The caller holds tasks.py's ledger lock."""
import copy
import grp
import hashlib
import json
import os
import platform
from pathlib import Path, PurePosixPath
import pwd
import re
import secrets
import selectors
import shlex
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
import unicodedata
import uuid
from datetime import datetime, timezone

import procid

try:
    import ledger_store
except ModuleNotFoundError as error:  # loaded by path (worker-profile of the setup repository): the module beside this file
    if error.name != "ledger_store":
        raise
    import importlib.util
    spec = importlib.util.spec_from_file_location("ledger_store", Path(__file__).with_name("ledger_store.py"))
    ledger_store = importlib.util.module_from_spec(spec)
    sys.modules["ledger_store"] = ledger_store
    spec.loader.exec_module(ledger_store)

try:
    import tomllib
except ModuleNotFoundError:   # before Python 3.11: tomli/ beside this file is tomllib's origin, unmodified
    if str(Path(__file__).resolve().parent) not in sys.path:
        sys.path.append(str(Path(__file__).resolve().parent))
    import tomli as tomllib

LIMIT = 2 * 1024 * 1024
DOC_LIMIT = 1024 * 1024
# How long an unanswered group creation must stay quiet before group-settle.
SETTLE_QUIET_SECONDS = 30
# How long after its intent a native start counts as in progress. The selection lease it used and the time limits
# of the native create calls (hc run 10 s, herdr agent start 35 s) all end sooner.
START_LEASE_SECONDS = 60
CONTROLLER_ENV = {'COS_CONTROLLER_PANE', 'COS_CONTROLLER_SESSION'}
SETTLEMENT_EVIDENCE_CLASS = 'group/session empty and attribution scan clean; detached unattributable descendants not observable (cooperative policy residual)'
# Controller amendment answer-2-legacy-settlement.md: a legacy (no native start) settle keeps
# its f7fe2ec record and says what it is; no managed consumer may accept this class.
LEGACY_SETTLEMENT_CLASS = 'legacy controller attestation; no native process proof'


def validate_install_tree(installs_root, executable):
    """Require user-owned, non-world-writable native installation components."""
    root = Path(installs_root).resolve(strict=True)
    binary = Path(executable).resolve(strict=True)
    if not root.is_absolute() or not binary.is_relative_to(root) or binary == root:
        raise ValueError('unsupported_codex_installation: native executable escapes mise installs')
    uid, primary_gid = os.getuid(), os.getgid()
    username = pwd.getpwuid(uid).pw_name
    parts = [root]
    current = root
    for component in binary.relative_to(root).parts:
        current = current / component
        parts.append(current)
    for index, path in enumerate(parts):
        info = os.lstat(path)
        expected_type = stat.S_ISREG(info.st_mode) if index == len(parts) - 1 else stat.S_ISDIR(info.st_mode)
        private_group = False
        if info.st_gid == primary_gid:
            try:
                group = grp.getgrgid(info.st_gid)
            except KeyError:
                group = None
            private_group = bool(group and group.gr_name == username and not group.gr_mem)
        if (not expected_type or info.st_uid != uid or info.st_mode & 0o002
                or (info.st_mode & 0o020 and not private_group)):
            raise ValueError(f'unsupported_codex_installation: unsafe {path} mode {stat.S_IMODE(info.st_mode):04o}')
    if not parts[-1].stat().st_mode & 0o111:
        raise ValueError(f'unsupported_codex_installation: not executable {binary}')
    return binary


def site_path(name, home):
    """site.json's repo_root or setup_checkout for the owner home (cos_site.home_path). ValueError when the site
    names none or its file is broken (cos_site.SiteError), so every check that needs it fails closed."""
    here = str(Path(__file__).resolve().parent)
    if here not in sys.path:
        sys.path.append(here)
    import cos_site
    found = cos_site.home_path(name, home)
    if found is None:
        raise ValueError(f'site.json names no {name}')
    return found


def codex_repository(cwd, owner_home, *, deadline=None):
    """Validate the selected local repository and any worktree backlinks."""
    cwd, owner_home = Path(cwd), Path(owner_home)
    if not cwd.is_absolute() or not owner_home.is_absolute() or cwd.resolve(strict=True) != cwd:
        raise ValueError('Codex cwd must be an existing canonical absolute directory')
    if not cwd.is_dir():
        raise ValueError('Codex cwd is not a directory')
    env = dict(os.environ, GIT_OPTIONAL_LOCKS='0')
    for key in ('GIT_DIR', 'GIT_WORK_TREE', 'GIT_COMMON_DIR', 'GIT_INDEX_FILE'):
        env.pop(key, None)
    def git(*args):
        try:
            timeout = 10 if deadline is None else min(10, deadline - time.monotonic())
            if timeout <= 0:
                raise ValueError('repository verification deadline exceeded')
            result = subprocess.run(['git', '-C', str(cwd), *args], env=env, check=True,
                                    capture_output=True, text=True, timeout=timeout)
        except (OSError, subprocess.SubprocessError) as error:
            raise ValueError('Codex cwd is not a valid local repository') from error
        return result.stdout.removesuffix('\n')
    if git('rev-parse', '--is-bare-repository') != 'false':
        raise ValueError('Codex cwd cannot be a bare repository')
    root = Path(git('rev-parse', '--show-toplevel')).resolve(strict=True)
    if not cwd.is_relative_to(root):
        raise ValueError('Codex cwd is outside its reported worktree')
    gitdir = Path(git('rev-parse', '--path-format=absolute', '--git-dir')).resolve(strict=True)
    common = Path(git('rev-parse', '--path-format=absolute', '--git-common-dir')).resolve(strict=True)
    managed = site_path('repo_root', owner_home).resolve(strict=True)
    main = common.parent
    if (common.name != '.git' or not common.is_dir() or main.parent != managed
            or (main / '.git').is_symlink() or (main / '.git').resolve(strict=True) != common):
        raise ValueError('Codex repository main checkout is not under the repository root')
    if root != main:
        marker = root / '.git'
        if marker.is_symlink() or not marker.is_file():
            raise ValueError('Codex worktree marker is missing or unsafe')
        content = marker.read_text(encoding='utf-8').removesuffix('\n')
        if not content.startswith('gitdir: '):
            raise ValueError('Codex worktree marker is malformed')
        marker_target = Path(content[len('gitdir: '):])
        if not marker_target.is_absolute():
            marker_target = marker.parent / marker_target
        backlink = (gitdir / 'gitdir').read_text(encoding='utf-8').removesuffix('\n')
        common_link = (gitdir / 'commondir').read_text(encoding='utf-8').removesuffix('\n')
        if (marker_target.resolve(strict=True) != gitdir or Path(backlink).resolve(strict=True) != marker
                or (gitdir / common_link).resolve(strict=True) != common
                or gitdir.parent != common / 'worktrees'):
            raise ValueError('Codex worktree backlinks do not match its main repository')
    elif gitdir != common:
        raise ValueError('Codex main checkout Git metadata differs')
    return {'cwd': str(cwd), 'root': str(root), 'gitdir': str(gitdir),
            'common_dir': str(common), 'main_root': str(main), 'managed_root': str(managed)}


def verified_cos_worktree(cwd, owner_home=None, work_root=None):
    """Return cwd when it is a verified CoS worktree of a repository under the site's repo_root, else None."""
    if not isinstance(cwd, (str, Path)) or not str(cwd):
        return None
    try:
        cwd_path = Path(cwd)
        home = Path(owner_home) if owner_home is not None else Path(os.path.expanduser('~'))
        base = (Path(work_root) if work_root is not None
                else Path(os.environ.get('COS_WORK_ROOT', '~/.local/share/cos-work')).expanduser()).resolve(strict=True)
        if not cwd_path.is_absolute() or cwd_path.resolve(strict=True) != cwd_path:
            return None
        if not cwd_path.is_relative_to(base) or cwd_path == base:
            return None
        facts = codex_repository(cwd_path, home)
        if facts['root'] == facts['main_root'] or str(cwd_path) != facts['root']:
            return None
        return facts['root']
    except (OSError, ValueError):
        return None


def codex_trust_evidence(cwd, owner_home, profile_config, *, deadline=None):
    """Compare source-owned main/profile trust without adding runtime grants."""
    facts = codex_repository(cwd, owner_home, deadline=deadline)
    def project_tables(path, label):
        try:
            data = read_bytes(path, limit=1024 * 1024)
            document = tomllib.loads(data.decode('utf-8'))
            projects = document.get('projects', {})
            if not isinstance(projects, dict) or any(not isinstance(value, dict) for value in projects.values()):
                raise ValueError('invalid project table')
            return projects
        except (OSError, UnicodeDecodeError, ValueError) as error:
            raise ValueError(f'codex_trust_converge_required: {label} {cwd}; converge required') from error
    main = project_tables(Path(owner_home) / '.codex' / 'config.toml', 'main')
    profile = project_tables(profile_config, 'profile')
    trusted = lambda projects: {key for key, value in projects.items() if value.get('trust_level') == 'trusted'}
    if not trusted(profile).issubset(trusted(main)):
        raise ValueError(f'codex_trust_converge_required: profile subset {cwd}; converge required')
    main_key = str(cwd) if str(cwd) in main else facts['main_root']
    profile_key = str(cwd) if str(cwd) in profile else facts['main_root']
    if main.get(main_key, {}).get('trust_level') != 'trusted':
        raise ValueError(f'codex_trust_converge_required: main {main_key}; converge required')
    if profile.get(profile_key, {}).get('trust_level') != 'trusted':
        raise ValueError(f'codex_trust_converge_required: profile {profile_key}; converge required')
    facts['main_projects_sha256'] = hashlib.sha256(compact(main).encode()).hexdigest()
    facts['profile_projects_sha256'] = hashlib.sha256(compact(profile).encode()).hexdigest()
    return facts


def workspace_facts(cwd, owner_home, base_commit, *, require_clean=True, deadline=None):
    facts = codex_repository(cwd, owner_home, deadline=deadline)
    if facts['root'] == facts['main_root']:
        raise ValueError('repository_write requires a dedicated worktree')
    if not isinstance(base_commit, str) or not re.fullmatch(r'(?:[a-f0-9]{40}|[a-f0-9]{64})', base_commit):
        raise ValueError('workspace base commit is invalid')
    env = dict(os.environ, GIT_OPTIONAL_LOCKS='0')
    for key in ('GIT_DIR', 'GIT_WORK_TREE', 'GIT_COMMON_DIR', 'GIT_INDEX_FILE'):
        env.pop(key, None)
    def git(*args):
        try:
            timeout = 10 if deadline is None else min(10, deadline - time.monotonic())
            if timeout <= 0:
                raise ValueError('workspace verification deadline exceeded')
            return subprocess.run(['git', '-C', facts['root'], *args], env=env, check=True,
                                  capture_output=True, timeout=timeout).stdout
        except (OSError, subprocess.SubprocessError) as error:
            raise ValueError('workspace Git facts cannot be verified') from error
    branch = git('symbolic-ref', '--quiet', '--short', 'HEAD').decode('utf-8').removesuffix('\n')
    head = git('rev-parse', '--verify', 'HEAD').decode('ascii').strip()
    if branch in {'main', 'master'} or not branch:
        raise ValueError('workspace requires a dedicated task branch')
    git('merge-base', '--is-ancestor', base_commit, head)
    if require_clean and git('status', '--porcelain=v1', '-z', '--untracked-files=all'):
        raise ValueError('workspace ownership requires a clean worktree')
    facts.update(branch=branch, head=head, base_commit=base_commit)
    return facts


def read_scope_snapshot(cwd):
    """Capture Git status and untracked identities without modifying the checkout."""
    cwd = Path(cwd)
    if not cwd.is_absolute() or cwd.resolve(strict=True) != cwd:
        raise ValueError('read-only scope cwd is not canonical')
    env = dict(os.environ, GIT_OPTIONAL_LOCKS='0', GIT_TERMINAL_PROMPT='0')
    for key in ('GIT_DIR', 'GIT_WORK_TREE', 'GIT_COMMON_DIR', 'GIT_INDEX_FILE'):
        env.pop(key, None)
    def git(*args):
        try:
            return subprocess.run(['git', '-C', str(cwd), *args], env=env, check=True,
                                  capture_output=True, timeout=10).stdout
        except (OSError, subprocess.SubprocessError) as error:
            raise ValueError('read-only scope Git status is unavailable') from error
    root_raw = git('rev-parse', '--show-toplevel').removesuffix(b'\n')
    root = Path(os.fsdecode(root_raw))
    if not root.is_absolute() or root.resolve(strict=True) != root or not cwd.is_relative_to(root):
        raise ValueError('read-only scope repository identity changed')
    def status():
        raw = git('status', '--porcelain=v1', '-z', '--untracked-files=all')
        records = raw.split(b'\0')
        if records[-1] != b'':
            raise ValueError('read-only scope status is incomplete')
        entries, index = {}, 0
        while index < len(records) - 1:
            entry = records[index]
            if len(entry) < 4 or entry[2:3] != b' ':
                raise ValueError('read-only scope status is malformed')
            code, name = entry[:2], os.fsdecode(entry[3:])
            if not name or name in entries:
                raise ValueError('read-only scope status has ambiguous paths')
            entries[name] = os.fsdecode(code)
            index += 1
            if b'R' in code or b'C' in code:
                if index >= len(records) - 1:
                    raise ValueError('read-only scope rename is incomplete')
                prior = os.fsdecode(records[index])
                if not prior or prior in entries:
                    raise ValueError('read-only scope rename is ambiguous')
                entries[prior] = 'rename-source'
                index += 1
        return raw, entries
    before, entries = status()
    untracked = {}
    for name, code in entries.items():
        if code != '??':
            continue
        path = root / name
        if not path.is_relative_to(root) or '..' in Path(name).parts:
            raise ValueError('untracked path leaves read-only scope')
        info = path.lstat()
        identity = {'device': info.st_dev, 'inode': info.st_ino, 'mode': info.st_mode,
                    'size': info.st_size, 'mtime_ns': info.st_mtime_ns}
        if stat.S_ISREG(info.st_mode):
            descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            try:
                opened = os.fstat(descriptor)
                if (opened.st_dev, opened.st_ino, opened.st_size, opened.st_mtime_ns) != (
                        info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns):
                    raise ValueError('untracked scope entry was replaced')
                digest = hashlib.sha256()
                while chunk := os.read(descriptor, 1024 * 1024):
                    digest.update(chunk)
                ended = os.fstat(descriptor)
                if (ended.st_dev, ended.st_ino, ended.st_size, ended.st_mtime_ns) != (
                        info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns):
                    raise ValueError('untracked scope entry changed while hashing')
                identity['sha256'] = digest.hexdigest()
            finally:
                os.close(descriptor)
        elif stat.S_ISLNK(info.st_mode):
            identity['link'] = os.readlink(path)
        else:
            raise ValueError('untracked scope entry is not a file or symlink')
        current = path.lstat()
        if (current.st_dev, current.st_ino, current.st_mode, current.st_size, current.st_mtime_ns) != (
                info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns):
            raise ValueError('untracked scope entry changed while reading')
        untracked[name] = identity
    unstaged = git('diff', '--binary', '--no-ext-diff', '--no-color')
    staged = git('diff', '--cached', '--binary', '--no-ext-diff', '--no-color')
    after, _ = status()
    if before != after:
        raise ValueError('read-only scope status changed during capture')
    return {'root': str(root), 'cwd': str(cwd), 'entries': entries, 'untracked': untracked,
            'status_sha256': hashlib.sha256(before).hexdigest(),
            'unstaged_sha256': hashlib.sha256(unstaged).hexdigest(),
            'staged_sha256': hashlib.sha256(staged).hexdigest()}


def compare_read_scope(before, after):
    if not isinstance(before, dict) or not isinstance(after, dict) or before.get('root') != after.get('root') \
            or before.get('cwd') != after.get('cwd'):
        raise ValueError('read-only scope snapshots are foreign')
    if before == after:
        return {'status': 'scope_clean', 'changed_paths': []}
    old, new = before.get('entries') or {}, after.get('entries') or {}
    changed = {name for name in set(old) | set(new) if old.get(name) != new.get(name)}
    old_untracked, new_untracked = before.get('untracked') or {}, after.get('untracked') or {}
    changed.update(name for name in set(old_untracked) | set(new_untracked)
                   if old_untracked.get(name) != new_untracked.get(name))
    if any(before.get(key) != after.get(key) for key in ('unstaged_sha256', 'staged_sha256')):
        changed.update(old)
        changed.update(new)
    return {'status': 'scope_changed_unattributed', 'changed_paths': sorted(changed)}


def verify_workspace_binding(root, task, owner_home, *, deadline=None):
    """Re-read the owner receipt and real branch/worktree facts before dispatch."""
    saved = task.get('workspace_receipt') or {}
    path = Path(saved.get('path') or '')
    if not path.is_absolute() or path.parent != Path(root) / task['id']:
        raise ValueError('workspace ownership is missing or belongs to another owner epoch')
    raw = read_bytes(path, limit=1024 * 1024)
    if hashlib.sha256(raw).hexdigest() != saved.get('sha256'):
        raise ValueError('workspace ownership receipt changed')
    receipt = json.loads(raw)
    origin = task.get('origin') or {}
    if (receipt.get('schema') != 'workspace-ownership-v1' or receipt.get('task') != task['id']
            or receipt.get('owner_epoch') != saved.get('owner_epoch')
            or receipt.get('action_id') != origin.get('action_id')
            or receipt.get('source_receipt_sha256') != origin.get('receipt_sha256')
            or receipt.get('authorization') not in {'task_created', 'owner_authorized_preexisting'}):
        raise ValueError('workspace ownership receipt scope changed')
    handoffs = [entry['handoff'] for entry in task.get('history', []) if 'handoff' in entry]
    offset = saved.get('handoff_count')
    if offset is None and receipt.get('owner') == task.get('owner') and receipt.get('owner_epoch') == owner_epoch(task):
        offset = len(handoffs)
    if type(offset) is not int or not 0 <= offset <= len(handoffs):
        raise ValueError('workspace ownership handoff origin is unavailable')
    current_owner = receipt.get('owner')
    def epoch(owner, count):
        return owner_epoch({'owner': owner, 'history': [{'handoff': item} for item in handoffs[:count]]})
    if epoch(current_owner, offset) != receipt.get('owner_epoch'):
        raise ValueError('workspace original owner epoch changed')
    transfers = saved.get('transfers') or []
    if not isinstance(transfers, list) or len(transfers) != len(handoffs) - offset:
        raise ValueError('workspace ownership transfer chain is incomplete')
    previous = saved['sha256']
    frozen_hash = hashlib.sha256(compact(saved.get('facts') or {}).encode()).hexdigest()
    for index, reference in enumerate(transfers, start=offset):
        transfer_path = Path(reference.get('path') or '') if isinstance(reference, dict) else Path('')
        if not transfer_path.is_absolute() or transfer_path.parent != path.parent:
            raise ValueError('workspace transfer receipt is foreign')
        transfer_raw = read_bytes(transfer_path, limit=1024 * 1024)
        digest = hashlib.sha256(transfer_raw).hexdigest()
        if digest != reference.get('sha256'):
            raise ValueError('workspace transfer receipt changed')
        change = handoffs[index]
        expected = {'schema': 'workspace-transfer-v1', 'task': task['id'],
                    'action_id': origin.get('action_id'), 'source_receipt_sha256': origin.get('receipt_sha256'),
                    'workspace_receipt_sha256': saved['sha256'], 'previous_sha256': previous,
                    'from_owner': current_owner, 'to_owner': change.get('to'),
                    'from_epoch': epoch(current_owner, index), 'to_epoch': epoch(change.get('to'), index + 1),
                    'facts_sha256': frozen_hash}
        if change.get('from') != current_owner or json.loads(transfer_raw) != expected:
            raise ValueError('workspace ownership transfer scope changed')
        current_owner, previous = change['to'], digest
    if current_owner != task.get('owner') or epoch(current_owner, len(handoffs)) != owner_epoch(task):
        raise ValueError('workspace ownership belongs to another owner epoch')
    facts = workspace_facts(task['cwd'], owner_home, receipt.get('base_commit'), require_clean=False, deadline=deadline)
    source = codex_repository(task['source_cwd'], owner_home, deadline=deadline)
    frozen = saved.get('facts') or {}
    keys = ('cwd', 'root', 'gitdir', 'common_dir', 'main_root', 'managed_root', 'branch', 'base_commit')
    if (receipt.get('worktree_path') != task['cwd'] or receipt.get('branch') != facts['branch']
            or facts['common_dir'] != source['common_dir']
            or any(facts.get(key) != frozen.get(key) for key in keys)):
        raise ValueError('workspace ownership or Git metadata changed')
    return facts


def native_executable_stat(path, *, deadline=None):
    """Inspect a canonical user-owned native executable via stat without reading binary bytes."""
    if deadline is not None and time.monotonic() >= deadline:
        raise ValueError('native executable verification deadline exceeded')
    path = Path(path)
    if not path.is_absolute() or path.resolve(strict=True) != path:
        raise ValueError('native executable is not canonical')
    directory(path.parent)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode) or before.st_uid != os.getuid() or not before.st_mode & 0o111:
            raise ValueError('native executable is not owned and executable')
        after = os.fstat(fd)
        current = os.stat(path, follow_symlinks=False)
        identity = lambda item: (item.st_dev, item.st_ino, item.st_size, item.st_mtime_ns)
        if identity(before) != identity(after) or identity(before) != identity(current):
            raise ValueError('native executable changed while inspecting')
        return {'device': before.st_dev, 'inode': before.st_ino,
                'size': before.st_size, 'mtime_ns': before.st_mtime_ns}
    finally:
        os.close(fd)


def inspect_installed_codex(owner_home, *, deadline=None):
    """Derive the native binary from the owner's mise and npm metadata, without executing Codex."""
    procid.require_linux('unsupported_codex_installation: managed codex')
    home = Path(owner_home)
    installs = (home / '.local/share/mise/installs').resolve(strict=True)
    mise = home / '.local/bin/mise'
    try:
        if not mise.is_file() or mise.is_symlink():
            raise ValueError('mise is missing or is a symlink')
        validate_install_tree(mise.parent, mise)
        env = dict(os.environ, HOME=str(home))
        timeout = 10 if deadline is None else min(10, deadline - time.monotonic())
        if timeout <= 0:
            raise ValueError('installed identity verification deadline exceeded')
        result = subprocess.run([str(mise), 'which', 'codex'], env=env, check=True,
                                capture_output=True, text=True, timeout=timeout)
        lines = result.stdout.splitlines()
        if len(lines) != 1 or len(lines[0]) > 4096:
            raise ValueError('mise returned an invalid launcher path')
        launcher = Path(lines[0]).resolve(strict=True)
        if not launcher.is_relative_to(installs) or not launcher.is_file():
            raise ValueError('launcher escapes mise installs')
        package_root = launcher.parent.parent
        package_raw = read_bytes(package_root / 'package.json', limit=1024 * 1024)
        package = json.loads(package_raw)
        version = package.get('version')
        if (package.get('name') != '@openai/codex' or not isinstance(version, str) or not version
                or (package_root / package.get('bin', {}).get('codex', '')).resolve(strict=True) != launcher):
            raise ValueError('launcher package metadata differs')
        machine = platform.machine().lower()
        variants = {('linux', 'x86_64'): ('linux-x64', 'x86_64-unknown-linux-musl', 'x64'),
                    ('linux', 'aarch64'): ('linux-arm64', 'aarch64-unknown-linux-musl', 'arm64')}
        if (sys.platform, machine) not in variants:
            raise ValueError('platform or architecture has no reviewed layout')
        suffix, triple, cpu = variants[(sys.platform, machine)]
        key = '@openai/codex-' + suffix
        spec = (package.get('optionalDependencies') or {}).get(key)
        match = re.fullmatch(r'npm:(@[^/]+/[^@]+)@([^@]+)', spec) if isinstance(spec, str) else None
        if not match or not match.group(2).startswith(version + '-' + suffix):
            raise ValueError('platform dependency is not the expected npm alias')
        platform_root = (package_root / 'node_modules' / key).resolve(strict=True)
        if not platform_root.is_relative_to(installs):
            raise ValueError('platform package escapes mise installs')
        platform_raw = read_bytes(platform_root / 'package.json', limit=1024 * 1024)
        native_package = json.loads(platform_raw)
        if (native_package.get('name') != match.group(1) or native_package.get('version') != match.group(2)
                or 'linux' not in native_package.get('os', []) or cpu not in native_package.get('cpu', [])):
            raise ValueError('platform package name, version or architecture differs from its alias')
        binary = validate_install_tree(installs, platform_root / 'vendor' / triple / 'bin' / 'codex')
        stat_info = native_executable_stat(binary, deadline=deadline)
        validate_install_tree(installs, binary)
        return {'native_executable': str(binary), 'native_executable_stat': stat_info,
                'launcher': str(launcher), 'launcher_version': version, 'platform_package': key,
                'platform_name': native_package['name'], 'platform_version': native_package['version'],
                'launcher_package_sha256': hashlib.sha256(package_raw).hexdigest(),
                'platform_package_sha256': hashlib.sha256(platform_raw).hexdigest()}
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError, AttributeError) as error:
        raise ValueError('unsupported_codex_installation: ' + str(error)) from error


def approved_floor_suffixes(home):
    """The worker-floor suffixes a Claude terminal launch may carry (bin/worker-profile worker_floor)."""
    floor = home / '.claude' / 'worker-floor'
    base = 'Bash,Read,Edit,Write,Skill,ToolSearch'
    return ([['--settings', str(floor / 'docs.json')]]
            + [['--settings', str(floor / 'impl.json'), '--tools', tools]
               for tools in (base, base + ',Agent', base + ',Agent,AskUserQuestion')])


def verify_floor_options(root, task, options):
    """Plan line 231 / L13: a Claude worker-floor suffix needs the deployed floor to equal its setup source."""
    if not isinstance(options, list) or len(options) < 2 or options[0] != '--settings':
        raise ValueError('Claude worker floor suffix is not a floor settings file')
    home = Path.home()
    floor = home / '.claude' / 'worker-floor'
    name = Path(options[1]).name
    if name not in {'docs.json', 'impl.json'} or Path(options[1]) != floor / name:
        raise ValueError('Claude worker floor suffix names an unknown floor')
    deployed = floor / name
    try:
        info = os.lstat(deployed)
    except OSError as error:
        raise ValueError('deployed Claude worker floor is unavailable') from error
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
        raise ValueError('deployed Claude worker floor must be a private regular file')
    source = site_path('setup_checkout', home) / 'cookbooks/claude-code/files/worker-floor' / name
    if hashlib.sha256(read_bytes(deployed, limit=DOC_LIMIT)).digest() != hashlib.sha256(
            read_bytes(source, limit=DOC_LIMIT)).digest():
        raise ValueError('deployed Claude worker floor differs from its setup source')
    return True


# Controller amendment Z1 (answer-3-required-tools.md): only a declaration is checked, never a connection.
REQUIRED_TOOL_EVIDENCE_CLASS = 'declared in deployed config; connection and auth not verified'


def private_config_bytes(path):
    """Read a setup-managed config the candidate runs with; it must be an owned private regular file."""
    path = Path(path)
    if not path.is_absolute():
        raise ValueError('tool declaration file must be absolute')
    info = os.lstat(path)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
        raise ValueError('tool declaration file must be a private regular file')
    return read_bytes(path)


def verify_required_tools(root, task, proposal, document):
    """Each required `mcp:<server>` must be declared in every eligible candidate's own config."""
    tools = proposal.get('required_tools') if isinstance(proposal, dict) else None
    if not isinstance(tools, list) or not tools or not isinstance(document, dict):
        return False
    servers = []
    for tool in tools:
        match = re.fullmatch(r'mcp:([A-Za-z0-9_.-]{1,64})', str(tool))
        if not match:
            return False
        servers.append(match.group(1))
    home = Path.home()
    declarations = []
    for name in proposal.get('candidates') or []:
        if name == 'codex':
            reference = (document.get('plans') or {}).get('codex') or {}
            raw = read_bytes(reference.get('path') or '', limit=DOC_LIMIT)
            if hashlib.sha256(raw).hexdigest() != reference.get('sha256'):
                return False
            plan = json.loads(raw)
            codex_home = home / '.agents' / 'codex-homes' / str(proposal.get('profile'))
            if not isinstance(plan, dict) or plan.get('codex_home') != str(codex_home):
                return False
            path = codex_home / 'config.toml'
            raw = private_config_bytes(path)
            declared = tomllib.loads(raw.decode('utf-8')).get('mcp_servers')
        elif name == 'claude':
            path = home / '.claude.json'
            raw = private_config_bytes(path)
            declared = json.loads(raw).get('mcpServers')
        elif name == 'agy':
            path = home / '.gemini' / 'config' / 'mcp_config.json'
            raw = private_config_bytes(path)
            declared = json.loads(raw).get('mcpServers')
        else:
            raise ValueError('unexpected candidate harness for tool verification: ' + str(name))
        if not isinstance(declared, dict):
            return False
        for tool, server in zip(tools, servers):
            entry = declared.get(server)
            if not isinstance(entry, dict) or not entry:
                return False
            declarations.append({'harness': name, 'tool': tool, 'path': str(path),
                                 'file_sha256': hashlib.sha256(raw).hexdigest(),
                                 'declaration_sha256': hashlib.sha256(compact(entry).encode()).hexdigest()})
    if not declarations:
        return False
    return {'schema': 'required-tools-declaration-v1', 'evidence_class': REQUIRED_TOOL_EVIDENCE_CLASS,
            'declarations': declarations}


def verify_installed_codex_executable(executable):
    return inspect_installed_codex(Path.home())['native_executable'] == str(executable)


def verify_quota_plan(root, task, plan, plan_sha256, *, deadline=None):
    """Validate a prepared, task-bound Codex status identity before the fixed RPC."""
    if (not re.fullmatch(r'[a-f0-9]{64}', str(plan_sha256)) or not isinstance(plan, dict)
            or plan.get('task_id') != task['id'] or plan.get('owner_epoch') != owner_epoch(task)
            or plan.get('origin_receipt_sha256') != (task.get('origin') or {}).get('receipt_sha256')
            or plan.get('harness') != 'codex' or plan.get('route') not in {'hc', 'herdr1'}
            or plan.get('launch_ready') is not True or plan.get('cwd') != task.get('cwd')):
        return False
    profile, model, effort = plan.get('profile'), plan.get('model'), plan.get('effort')
    if (profile not in {'common', 'dev', 'cos', 'writing'} or not isinstance(model, str) or not model
            or effort not in {'low', 'medium', 'high', 'xhigh', 'max', 'ultra'}):
        return False
    home = Path.home()
    profile_home = home / '.agents' / 'codex-homes' / profile
    profile_path = profile_home / 'AGENTS.md'
    if (plan.get('profile_file') != str(profile_path) or plan.get('codex_home') != str(profile_home)
            or plan.get('env_set') != {'CODEX_HOME': str(profile_home)}
            or plan.get('env_unset') != ['CLAUDE_CODE_EFFORT_LEVEL', 'OPENAI_API_KEY', 'CODEX_API_KEY']
            or plan.get('argv') != ['codex', '--no-daemon', '-C', task['cwd'], '-m', model,
                                    '-c', 'model_reasoning_effort="' + effort + '"',
                                    '-c', 'project_doc_max_bytes=0']):
        return False
    if task.get('workspace_mode') == 'repository_write':
        verify_workspace_binding(root, task, home, deadline=deadline)
    elif task.get('workspace_mode') != 'repository_read':
        return False
    source_repo = codex_repository(task['source_cwd'], home, deadline=deadline)
    trust = codex_trust_evidence(task['cwd'], home, profile_home / 'config.toml', deadline=deadline)
    if trust != plan.get('codex_trust') or source_repo['common_dir'] != trust['common_dir']:
        return False
    source = Path(plan.get('source_root') or '')
    source_facts = codex_repository(source, home, deadline=deadline)
    expected_source = Path(source_facts['root']) / 'cookbooks/claude-code/files/instructions/generated'
    if (source != expected_source or source_facts['main_root'] != str(site_path('setup_checkout', home))):
        return False
    layers = ['common'] if profile == 'common' else ['common', profile]
    rendered = b'\n'.join(read_bytes(source / (layer + '.codex.md'), limit=32768) for layer in layers)
    if (len(rendered) > 32768 or len(rendered) != plan.get('instruction_bytes')
            or hashlib.sha256(rendered).hexdigest() != plan.get('instruction_sha256')
            or read_bytes(profile_path, limit=32768) != rendered):
        return False
    catalog = Path(plan.get('catalog_path') or '')
    task_dir = Path(root) / task['id']
    if not catalog.is_absolute() or not catalog.is_relative_to(task_dir):
        return False
    # 4 MiB: a real ~/.codex/models_cache.json passed 1 MiB; the sha256 below
    # still pins the exact bytes the plan was prepared from.
    raw = read_bytes(catalog, limit=4 * 1024 * 1024)
    if hashlib.sha256(raw).hexdigest() != plan.get('catalog_sha256'):
        return False
    document = json.loads(raw)
    models = document.get('models') if isinstance(document, dict) else None
    if not isinstance(models, list) or not any(isinstance(item, dict) and item.get('slug') == model
            and any(isinstance(level, dict) and level.get('effort') == effort
                    for level in item.get('supported_reasoning_levels', [])) for item in models):
        return False
    executable = Path(plan.get('native_executable') or '')
    installed = inspect_installed_codex(home, deadline=deadline)
    return (executable.name == 'codex' and plan.get('installed_codex') == installed
            and str(executable) == installed['native_executable']
            and plan.get('native_executable_stat') == installed['native_executable_stat'])


def verify_claude_plan(root, task, plan):
    """Re-render the deployed Claude profile and enforce the task-bound recipe."""
    if (not isinstance(plan, dict) or plan.get('task_id') != task['id']
            or plan.get('owner_epoch') != owner_epoch(task)
            or plan.get('origin_receipt_sha256') != (task.get('origin') or {}).get('receipt_sha256')
            or plan.get('harness') != 'claude' or plan.get('route') not in {'hc', 'herdr1'}
            or plan.get('launch_ready') is not True or plan.get('cwd') != task.get('cwd')):
        return False
    profile, model, effort = plan.get('profile'), plan.get('model'), plan.get('effort')
    if (profile not in {'common', 'dev', 'cos', 'writing'} or not isinstance(model, str) or not model
            or effort not in {'low', 'medium', 'high', 'xhigh', 'max'}):
        return False
    home = Path.home()
    deployed = home / '.agents/profiles' / (profile + '.claude.md')
    config_home = os.environ.get('CLAUDE_CONFIG_DIR') or str(home / '.claude')
    session = plan.get('native_session_id')
    try:
        valid_session = isinstance(session, str) and str(uuid.UUID(session, version=4)) == session and uuid.UUID(session).version == 4
    except (ValueError, AttributeError):
        valid_session = False
    if (not os.path.isabs(config_home) or os.path.normpath(config_home) != config_home
            or plan.get('claude_config_home') != config_home or plan.get('profile_file') != str(deployed)
            or plan.get('env_set') != {'CLAUDE_CODE_DISABLE_CLAUDE_MDS': '1'}
            or plan.get('env_unset') != ['CLAUDE_CODE_EFFORT_LEVEL']
            or not valid_session
            or plan.get('argv') != ['claude', '--model', model, '--effort', effort,
                                    '--append-system-prompt-file', str(deployed), '--session-id', session]):
        return False
    # S1: a terminal Claude plan carries an approved worker floor whose deployed file matches setup.
    floor = plan.get('worker_floor')
    try:
        if floor not in approved_floor_suffixes(home) or verify_floor_options(root, task, floor) is not True:
            return False
    except ValueError:
        return False
    if task.get('workspace_mode') == 'repository_write':
        verify_workspace_binding(root, task, home)
    elif task.get('workspace_mode') not in {'repository_read', 'no_repository'}:
        return False
    source = Path(plan.get('source_root') or '')
    source_facts = codex_repository(source, home)
    expected_source = Path(source_facts['root']) / 'cookbooks/claude-code/files/instructions/generated'
    if source != expected_source or source_facts['main_root'] != str(site_path('setup_checkout', home)):
        return False
    layers = ['common'] if profile == 'common' else ['common', profile]
    rendered = b'\n'.join(read_bytes(source / (layer + '.claude.md')) for layer in layers)
    return (len(rendered) == plan.get('instruction_bytes')
            and hashlib.sha256(rendered).hexdigest() == plan.get('instruction_sha256')
            and read_bytes(deployed) == rendered)


def verify_auto_dispatch(root, task, attempt, args):
    """Recompute the registered lease and bind it to this reserved attempt."""
    import tasks
    if attempt.get('native_started') and verify_started_attempt(root, task, attempt) is not True:
        raise ValueError('native worker process is not verified')
    if ((attempt.get('native_start') or {}).get('state') == 'intent'
            and ((attempt.get('placement') or {}).get('target') or {}).get('route') == 'hc'
            and (attempt.get('placement') or {}).get('state') == 'started'):
        verify_pending_hc_start(root, task, attempt)
    document, verified = tasks.verify_current_selection(root, task, allow_reserved=True,
        pending_allocation=getattr(args, '_pending_allocation', None), pending_start=getattr(args, '_pending_start', None))
    reservation = (task.get('quota_selection') or {}).get('reservation') or {}
    if reservation != {'attempt': attempt.get('number'), 'nonce': attempt.get('nonce')}:
        raise ValueError('quota selection is not bound to this attempt and nonce')
    outcome = verified['decision']['outcome']
    reference = document['plans'].get(attempt.get('kind')) or {}
    frozen_path = attempt.get('default_plan') if attempt.get('kind') == 'agy' else attempt.get('plan')
    cell = verified['context']['row']['cells'].get(attempt.get('kind'))
    if attempt.get('kind') == 'codex' and cell is None:
        cell = verified['context']['row'].get('codex_quota_fallback')
    frozen_plan = attempt.get('default_launch_plan') if attempt.get('kind') == 'agy' else attempt.get('launch_plan')
    current_plan = json.loads(read_bytes(reference.get('path') or '', limit=1024 * 1024))
    if (outcome.get('selected') != attempt.get('kind') or reference.get('path') != frozen_path
            or attempt.get('route') != document.get('route') or attempt.get('profile') != document.get('profile')
            or not isinstance(cell, dict) or attempt.get('model') != cell.get('model')
            or attempt.get('effort') != cell.get('effort') or frozen_plan != current_plan):
        raise ValueError('reserved worker differs from registered selection')
    return True


class Conflict(ValueError):
    """A document version changed; reapply the same intent to a fresh value."""


class NativeRejected(ValueError):
    """An acknowledged rejection or pre-dispatch refusal, not a lost response."""
    def __init__(self,message,pre_dispatch=False):
        super().__init__(message)
        self.pre_dispatch=pre_dispatch


def compact(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False)


def group_key(owner, target):
    canonical = dict(target, route='herdr1' if target['route'] == 'herdr' else target['route'])
    return hashlib.sha256(compact(dict(creator_owner=owner, **canonical)).encode()).hexdigest()


def attempt_work_root(base, state_root, task_id, number):
    """<base>/<task>/<attempt>, the attempt's scratch and checkout root (references/ledger.md).

    Only the path is recorded; the worker creates it. It must lie outside the ledger,
    except in the rollback layout (COS_WORK_ROOT set to the state root), where it is a
    subdirectory of the task's own directory.
    """
    base, state_root = Path(base), Path(state_root).resolve()
    if not base.is_absolute() or base.resolve() != base or base == Path(base.anchor):
        raise ValueError('work root base must be a canonical absolute directory below /')
    if not re.fullmatch(r'[a-f0-9]{16}', str(task_id)) or type(number) is not int or number < 1:
        raise ValueError('work root needs a task ID and an attempt number')
    path = base / task_id / str(number)
    if base != state_root and (base.is_relative_to(state_root) or state_root.is_relative_to(base)):
        raise ValueError('work root must be outside the ledger directory: '+str(base))
    for parent in [base, base / task_id, path]:
        if parent.is_symlink() or (parent.exists() and not parent.is_dir()):
            raise ValueError('work root is not a plain directory: '+str(parent))
    return str(path)


def directory(path, create=False):
    path = Path(path).absolute()
    for parent in [*reversed(path.parents), path]:
        try:
            info = parent.lstat()
        except FileNotFoundError:
            if not create:
                raise
            parent.mkdir(mode=0o700)
            info = parent.lstat()
        if not stat.S_ISDIR(info.st_mode):
            raise ValueError('directory is not a plain directory: '+str(parent))
    return path


def read_bytes(path, limit=LIMIT):
    path = Path(path)
    if '..' in path.parts:
        raise ValueError('record path cannot traverse parents')
    directory(path.parent)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as error:
        raise ValueError('cannot read regular record: '+str(path)) from error
    with os.fdopen(fd, 'rb') as stream:
        before = os.fstat(stream.fileno())
        if not stat.S_ISREG(before.st_mode):
            raise ValueError('record is not a regular file: '+str(path))
        data = stream.read(limit + 1)
        after = os.fstat(stream.fileno())
        current = os.stat(path, follow_symlinks=False)
        identity = lambda item: (item.st_dev, item.st_ino, item.st_size, item.st_mtime_ns)
        if identity(before) != identity(after) or identity(before) != identity(current):
            raise ValueError('record changed during read: '+str(path))
    if len(data) > limit:
        raise ValueError('record exceeds size limit: '+str(path))
    return data


def write_json(path, value, exclusive=False):
    path = Path(path)
    directory(path.parent, create=True)
    data = (compact(value)+'\n').encode()
    if len(data) > LIMIT:
        raise ValueError('record exceeds size limit')
    if exclusive:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        temporary = None
    else:
        if path.exists() or path.is_symlink():
            read_bytes(path)
        fd, temporary = tempfile.mkstemp(prefix='.placement-', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if temporary:
            os.replace(temporary, path)
        parent_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(parent_fd)
        finally:
            os.close(parent_fd)
    finally:
        if temporary and os.path.exists(temporary):
            os.unlink(temporary)


def read_registry(root):
    path = Path(root) / 'worker-spaces.json'
    if not path.exists() and not path.is_symlink():
        return {'version': 1, 'groups': {}}
    value = json.loads(read_bytes(path))
    if (not isinstance(value, dict) or value.get('version') != 1
            or not isinstance(value.get('groups'), dict)):
        raise ValueError('invalid worker space registry')
    return value


def save_registry(root, value):
    directory(root, create=True)
    os.chmod(root, 0o700)
    write_json(Path(root) / 'worker-spaces.json', value)


def receipt(path, native_response):
    write_json(path, native_response, exclusive=True)
    return str(path), hashlib.sha256(read_bytes(path)).hexdigest()


def check_receipt(record):
    path, expected = record.get('creation_receipt'), record.get('creation_sha256')
    if not path or not expected or not Path(path).is_absolute():
        raise ValueError('missing creation receipt or hash')
    raw = read_bytes(path)
    if hashlib.sha256(raw).hexdigest() != expected:
        raise ValueError('creation receipt hash changed')
    document = json.loads(raw)
    if isinstance(document, dict) and document.get('schema') == 'hc-creation-v1':
        intent = record.get('hc_start_intent') or {}
        intent_path = Path(intent.get('path') or '')
        if (not intent_path.is_absolute() or document.get('intent_sha256') != intent.get('sha256')
                or hashlib.sha256(read_bytes(intent_path)).hexdigest() != intent.get('sha256')
                or not isinstance(document.get('native_response'), dict)):
            raise ValueError('hc creation receipt cites a foreign start intent')
        return document['native_response']
    return document


def native(argv, env=None, raw=False, timeout=10):
    with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as errors:
        result = subprocess.run(argv, env=env, stdin=subprocess.DEVNULL,
                                stdout=output, stderr=errors, timeout=timeout)
        output.seek(0); errors.seek(0)
        data = output.read(LIMIT + 1)
        error = errors.read(1000)
    if len(data) > LIMIT:
        raise ValueError('native response exceeds 2 MiB')
    if result.returncode:
        message=error.decode(errors='replace')
        try: failure=json.loads(message).get('error',{})
        except (ValueError,AttributeError): failure={}
        if not isinstance(failure,dict):failure={}
        code=failure.get('code','') if isinstance(failure,dict) else ''
        acknowledged=(isinstance(code,str) and bool(code) and not any(word in code for word in ('transport','timeout','connection')))
        acknowledged=acknowledged or failure.get('kind') in {'invalid_params','invalid_request','not_found','spawn_failed','blocked','conflict'}
        raise (NativeRejected if acknowledged else ValueError)('native command failed: '+message)
    return data.decode() if raw else json.loads(data)


# Host-qualified controller ids (ledger design M11). A personal Mac's client config carries
# "owner_host": "mac.<name>" (cookbook cos-ledger-client, listed Macs only). Its controllers then own the
# ledger as `mac.<name>/<local id>`: the local id is what the caller-context helper resolves (`hc:<ns>#<t>`,
# `<socket>#<pane>`), so two hosts never share an owner id, a fresh-worker pane sentinel (U#PANE#<endpoint>)
# or a lease key. `mac.<name>#<pane>` (no local endpoint) is accepted as a qualified id too; it is what the
# control function's QUALIFIED_ENDPOINT also accepts. Without owner_host (the legacy controller host) ids stay
# unqualified and nothing below changes them. Unqualified ids belong to the legacy controller host (site.json
# legacy_session), as lambda_handler.Caller.owns rules.
OWNER_HOST = re.compile(r'mac\.[a-z][a-z0-9-]{0,30}')
LEDGER_CONFIG_ENV = 'COS_LEDGER_CONFIG'
LEDGER_CONFIG = '~/.config/cos-ledger/config.json'


def owner_host(path=None):
    """This host's owner qualifier, mac.<name>, from the ledger client config; None when it has none.

    An absent or unreadable config, or one without owner_host, means None: today's unqualified ids. A config
    that names owner_host is checked and refused (ValueError) unless it is a personal config whose
    session_name is the same mac.<name>: a Mac must never fall back to unqualified ids by a typo."""
    path = Path(path or os.environ.get(LEDGER_CONFIG_ENV) or LEDGER_CONFIG).expanduser()
    try:
        config = json.loads(path.read_bytes())
    except (OSError, ValueError):
        return None
    if not isinstance(config, dict) or 'owner_host' not in config:
        return None
    host = config['owner_host']
    if (not isinstance(host, str) or not OWNER_HOST.fullmatch(host) or config.get('boundary') != 'personal'
            or config.get('session_name') != host):
        raise ValueError('ledger config owner_host must be mac.<name>, equal to session_name, on a personal host')
    return host


def split_owner(owner):
    """(qualifier, local id) of a controller id. qualifier is mac.<name> for a host-qualified id, else None;
    the local id is None for the bare `mac.<name>#<pane>` form."""
    if not isinstance(owner, str) or '#' not in owner:
        raise ValueError('a controller owner id is <endpoint>#<pane>')
    endpoint, _, pane = owner.rpartition('#')
    head, slash, rest = endpoint.partition('/')
    if OWNER_HOST.fullmatch(head):
        if not pane:
            raise ValueError('a host-qualified owner id needs a pane')
        if not slash:
            return head, None
        if not rest or OWNER_HOST.fullmatch(rest.partition('/')[0]):
            raise ValueError('a host-qualified owner id names one host and a local id')
        return head, rest+'#'+pane
    if OWNER_HOST.fullmatch(endpoint.split('/')[0]) or not pane:
        raise ValueError('malformed controller owner id')
    return None, owner


def qualify_owner(local, host=None):
    """The ledger owner id of a local controller id on this host (host: owner_host())."""
    qualifier, _ = split_owner(local)
    if qualifier is not None:
        raise ValueError('the caller resolved an already host-qualified id')
    return local if host is None else host+'/'+local


def local_owner(owner, host=None):
    """The local controller id of an owner that belongs to this host; ValueError for another host's id."""
    qualifier, local = split_owner(owner)
    if qualifier != host:
        raise ValueError('controller owner %s belongs to %s, not this host (%s)'
                         % (owner, qualifier or 'the legacy controller host', host or 'unqualified'))
    if local is None:
        raise ValueError('controller owner %s names no local endpoint on this host' % owner)
    return local


CALLER_CONTEXT_ENV = 'COS_CALLER_CONTEXT'
CALLER_CONTEXT = '~/.agents/skills/herdr/caller-context.py'


def hosts_own(home, service=False):
    """Whether this process works on the ledger of this host: its root is one of the places the account's home
    (not $HOME) gives the ledger, or, for service, it uses the account's own ledger client config."""
    def place(name):
        return Path(str(home) + name[1:] if name.startswith('~/') else name).resolve()

    config = place(LEDGER_CONFIG)
    named = (ledger_store.read_client_config(config) or {}).get('ledger_root')
    roots = [ledger_store.LEDGER_ROOT, ledger_store.LEGACY_ROOT] + ([named] if named else [])
    return (ledger_store.default_root() in [place(root) for root in roots]
            or service and ledger_store.client_config_path().resolve() == config)


def caller_context(service=False):
    """The program whose `resolve` answer proves the calling controller, for every command that asks for it.

    COS_CALLER_CONTEXT may name any program, so that a test can act as any controller. The answer of a substituted
    program proves nothing: it is refused for this host's own ledger and, with service (a command that writes to the
    ledger service whatever its root is), under this host's own ledger client config. There the program is the one in
    the account's home, whatever $HOME says. A controller never sets the variable, a stand-in controller included.

    This stops a mistake or an inherited environment. It does not stop a program that runs as the same account and
    means harm: such a program can write the ledger itself."""
    home = Path(pwd.getpwuid(os.getuid()).pw_dir)
    if hosts_own(home, service):
        if CALLER_CONTEXT_ENV in os.environ:
            raise ValueError(CALLER_CONTEXT_ENV + ' is refused for the ledger of this host: a substituted program '
                             'proves no controller; unset it')
        return home / CALLER_CONTEXT[2:]
    return Path(os.environ.get(CALLER_CONTEXT_ENV, CALLER_CONTEXT)).expanduser()


def caller_proof(owner):
    proof = native([sys.executable, str(caller_context()), 'resolve'])
    found = proof_owner(proof)
    if not proof.get('verified') or found != owner:
        raise ValueError('placement requires the verified controller owner')
    return proof


def owner_epoch(task):
    handoffs = [entry['handoff'] for entry in task.get('history', []) if 'handoff' in entry]
    return hashlib.sha256(compact(dict(owner=task['owner'], handoffs=handoffs)).encode()).hexdigest()


def started_owner_epoch(task, attempt):
    """Return the epoch that created a started attempt, proven from the handoff chain."""
    current = owner_epoch(task)
    recorded = attempt.get('owner_epoch') or current
    if recorded == current:
        return current
    handoffs = [entry['handoff'] for entry in task.get('history', []) if 'handoff' in entry]
    for index, change in enumerate(handoffs):
        creator = {'owner': change.get('from'), 'history': [{'handoff': item} for item in handoffs[:index]]}
        if attempt.get('creator_owner') == change.get('from') and owner_epoch(creator) == recorded:
            return recorded
    raise ValueError('attempt creation owner epoch is not in the task handoff chain')


def started_native_identity(task, attempt):
    """Return the executable identity selected for a started attempt.

    Handoff drops the quota selection, so a handed-off agy attempt uses its frozen
    plan; launch_recipe must have verified that plan before this is called.
    """
    selection = task.get('quota_selection')
    if not selection and attempt.get('kind') == 'agy' and started_owner_epoch(task, attempt) != owner_epoch(task):
        return attempt['default_launch_plan']
    return (((selection or {}).get('context') or {}).get('plans') or {}).get(attempt['kind']) or {}


def _helper_resolver(action):
    path = Path(pwd.getpwuid(os.getuid()).pw_dir) / '.agents/skills/herdr/caller-context.py'
    return native([sys.executable, str(path), action])


def resolve_helper_caller(mode):
    if 'COS_CALLER_CONTEXT' in os.environ:
        raise ValueError('helper authentication rejects a substituted proof provider')
    proof = _helper_resolver('verify' if mode == 'visual' else 'resolve')
    if not isinstance(proof, dict) or proof.get('verified') is not True:
        raise ValueError('managed helper did not verify the actual caller')
    if mode == 'visual' and proof.get('method') != 'session-visual-challenge':
        raise ValueError('visual proof must be consumed by the managed verifier')
    if mode == 'resolve' and proof.get('method') not in {
            'foreground-ancestry','foreground-resume-session','hc-foreground-ancestry'}:
        raise ValueError('helper caller used an unsupported managed proof method')
    return proof


def proof_owner(proof):
    """The ledger owner id a caller proof stands for: the resolved local id, host-qualified on a Mac."""
    local = proof.get('owner') or (str(proof.get('socket', ''))+'#'+str(proof.get('pane_id', '')))
    host = owner_host()
    return local if host is None else qualify_owner(local, host)


ROUTE_BY_METHOD = {'hc-foreground-ancestry': ('hc', 'server'),
                   'foreground-ancestry': ('herdr1', 'session'),
                   'foreground-resume-session': ('herdr1', 'session')}


def derive_route(proof):
    """Turn a resolved caller proof into the only local terminal route it permits."""
    route, field = ROUTE_BY_METHOD.get(proof.get('method'), (None, None))
    session = proof.get(field) if field else None
    if proof.get('verified') is not True or not isinstance(session, str) or not session:
        raise ValueError('no worker route: the controller is unverified or used an unsupported proof method')
    return dict(route=route, session=session, owner=proof_owner(proof), method=proof['method'])


def target_native(target, *args, raw=False):
    if target['route'] == 'hc':
        if 'HC_SOCKET' in os.environ:
            raise ValueError('HC_SOCKET override is forbidden')
        return native(['hc', *args], env=dict(os.environ, HC_SESSION=target['session']), raw=raw)
    prefix = ['herdr', '--machine', target['machine_id']] if target['machine_id'] else ['herdr', '--session', target['session']]
    return native([*prefix, *args], raw=raw)


def process_facts(argv):
    argv=list(argv or [])
    original=hashlib.sha256(compact(argv).encode()).hexdigest()
    if argv and Path(argv[0]).name == 'env':
        argv=argv[1:]
        while argv:
            if argv[0] in {'-u','--unset'}:
                argv=argv[2:]
            elif '=' in argv[0] and not argv[0].startswith('-'):
                argv=argv[1:]
            else:
                break
    program=Path(argv[0]).name if argv else None
    session=None
    for index,value in enumerate(argv[:-1]):
        if value in {'resume','--resume','--session-id'} and re.fullmatch(r'[0-9a-f-]{36}',argv[index+1]):
            session=argv[index+1]
        elif value == '--conversation' and re.fullmatch(r'[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}', argv[index+1]):
            session=argv[index+1]
    return dict(argv_sha256=original,program=program,native_session=session)


def primary_foreground_process(process):
    """Return the sole foreground process, or the PGID leader when children share it."""
    if not isinstance(process, dict):
        return None
    foreground = process.get('foreground_processes')
    if not isinstance(foreground, list) or not foreground:
        return None
    if len(foreground) == 1:
        item = foreground[0]
        return item if isinstance(item, dict) and item.get('pid') else None
    pgid = process.get('foreground_process_group_id')
    if type(pgid) is not int or pgid <= 0:
        return None
    leaders = [p for p in foreground if isinstance(p, dict) and p.get('pid') == pgid]
    if len(leaders) != 1:
        return None
    return leaders[0]


def native_identity(target, pane):
    """Identity and process facts only; never store terminal text or environments."""
    if target['route'] == 'hc':
        core = target_native(target, 'server', 'status', '--json')['core']['id']
        if core != target['socket_or_core']:
            raise ValueError('authority target core changed')
        item = target_native(target, 'get', '--json', pane)
        if item.get('address') != pane or item.get('state') != 'live':
            raise ValueError('authority terminal is absent/finished')
        if target_native(target, 'server', 'status', '--json')['core']['id'] != core:
            raise ValueError('core changed during native identity read')
        labels = item.get('labels', {})
        foreground = item.get('foreground') or {}
        return dict(route='hc', core_id=core, pane=pane, terminal_id=pane,
            created_ms=item.get('created_ms'), name=item.get('name'), launch=process_facts(item.get('argv')),
            pid=item.get('pid'), foreground_pid=foreground.get('pid'),
            foreground=process_facts(foreground.get('argv')), cwd=foreground.get('cwd') or item.get('cwd'),
            workspace_id=labels.get('herdr.space'), tab_id=labels.get('herdr.tab'),
            labels={key:value for key,value in labels.items() if key in
                {'herdr.space','herdr.tab','cos.owner','cos.allocation','cos.role','cos.task'}})
    if not target['machine_id']:
        status = target_native(target, 'status', 'server', raw=True)
        if ('socket: '+target['socket_or_core']) not in status.splitlines():
            raise ValueError('authority target socket changed')
    raw_pane = pane.rpartition('#')[2] if pane.startswith('machine:') else pane
    item = target_native(target, 'pane', 'get', raw_pane)['result']['pane']
    agent = target_native(target, 'agent', 'get', raw_pane)['result']['agent']
    process = target_native(target, 'pane', 'process-info', '--pane', raw_pane)['result']['process_info']
    lead = primary_foreground_process(process)
    if (lead is None
            or item.get('pane_id') != raw_pane or not item.get('terminal_id')
            or agent.get('terminal_id') != item.get('terminal_id') or agent.get('agent') != item.get('agent')):
        raise ValueError('incomplete or conflicting native agent/process identity')
    return dict(route='herdr1', pane=pane, native_pane=raw_pane, terminal_id=item['terminal_id'],
        name=agent.get('name'), kind=agent.get('agent'), workspace_id=item.get('workspace_id'),
        tab_id=item.get('tab_id'), pid=process.get('shell_pid'), foreground_pid=lead['pid'],
        foreground=process_facts(lead.get('argv')), cwd=lead.get('cwd') or item.get('cwd'))


def snapshot_identity(snapshot):
    return {key:value for key,value in snapshot.items() if key != 'cwd'}


def controller_identity(target, owner):
    endpoint, _, pane = local_owner(owner, owner_host()).rpartition('#')
    if ((target['route'] == 'hc' and endpoint != 'hc:'+target['session'])
            or (target['route'] == 'herdr1' and not target['machine_id'] and endpoint != target['socket_or_core'])):
        raise ValueError('controller owner is not on the authority endpoint')
    if target['machine_id']:
        raise ValueError('remote delegation has no local controller attestation route')
    return dict(native_identity(target, pane), owner=owner)


def same_controller(expected, actual):
    if snapshot_identity(expected) != snapshot_identity(actual):
        raise ValueError('controller identity/process was replaced')


def current_attempt(task, args, required=True):
    if not task.get('attempts'):
        raise ValueError('helper authority requires a reserved attempt')
    attempt = task['attempts'][-1]
    if task['state'] not in {'starting', 'running'}:
        raise ValueError('delegation requires an active task')
    if attempt.get('ended_at'):
        raise ValueError('delegation ends with its attempt')
    if task.get('worker_settled'):
        raise ValueError('a settled worker has no helper authority')
    number, nonce = getattr(args, 'attempt_number', None), getattr(args, 'nonce', None)
    if required or number is not None or nonce is not None:
        if number != attempt['number']:
            raise ValueError('helper caller named a stale attempt')
        if nonce != attempt.get('nonce'):
            raise ValueError('helper caller named a stale nonce')
    return attempt


def verify_attempt_worker(root, task, worker, target, proof=None, expected=None, allow_recovery=False):
    """Validate this task's worker receipt and the freshly observed native worker."""
    attempt = task['attempts'][-1]
    if task.get('quota_policy') == 'auto-v1' and verify_started_attempt(root, task, attempt) is not True:
        raise ValueError('managed worker process proof is unavailable')
    if not attempt.get('pane'):
        raise ValueError('delegation requires a bound worker')
    member = attempt.get('placement')
    if member is not None:
        if (member.get('task_id') != task['id'] or member.get('attempt') != attempt['number']
                or member.get('role') != 'worker'):
            raise ValueError('receipt is not this task/attempt worker')
        if member.get('target') != target or member.get('pane') != attempt['pane']:
            raise ValueError('worker binding/target differs from its receipt')
        # Construct only a read adapter; no caller/controller proof is manufactured.
        backend = receipt_adapter(target)
        validate_record(root, backend, member)
        group = history_group(read_registry(root), member['group_key'], member['generation'])
        if (group['creator_owner'] != member['creator_owner'] or group['target'] != target
                or group['key'] != group_key(group['creator_owner'], target)):
            raise ValueError('worker controller/group provenance changed')
        matches = [m for m in group['members'] if m.get('allocation_id') == member['allocation_id']]
        if (len(matches) != 1 or any(matches[0].get(key) != member.get(key) for key in
                ('task_id','attempt','role','creator_owner','target','generation','pane','terminal_id',
                 'creation_receipt','creation_sha256','native_receipt','native_sha256'))):
            raise ValueError('worker is not the original group member')
        for field in ('pane','terminal_id','workspace_id','tab_id'):
            if worker.get(field) != member.get(field):
                raise ValueError('native worker location/terminal changed: '+field)
        if target['route'] == 'hc':
            if worker.get('core_id') != member.get('core_id') or worker.get('created_ms') != member.get('created_ms'):
                raise ValueError('hc worker creation identity changed')
            for key,value in member['labels'].items():
                if worker.get('labels', {}).get(key) != value:
                    raise ValueError('hc worker label changed: '+key)
            raw = backend.creation_facts(check_receipt(member),member)
            if not allow_recovery and (worker.get('launch',{}).get('argv_sha256') != process_facts(raw.get('argv'))['argv_sha256']
                    or worker.get('pid') != member.get('pid')):
                raise ValueError('hc worker recovered/replaced its native program')
    else:
        for field in ('terminal_id','created_ms','core_id'):
            if attempt.get(field) is not None and attempt[field] != worker.get(field):
                raise ValueError('legacy historical identity conflicts: '+field)
    if worker.get('name') != attempt.get('agent'):
        raise ValueError('native worker name changed')
    if target['route'] == 'herdr1' and worker.get('kind') != attempt['kind']:
        raise ValueError('native worker kind changed')
    if worker.get('foreground',{}).get('program') != attempt['kind']:
        raise ValueError('native foreground is not the reserved worker harness')
    if proof is not None:
        if target['route'] == 'hc':
            if (proof.get('method') != 'hc-foreground-ancestry' or proof.get('server') != target['session']
                    or proof.get('terminal_id') != worker['pane']
                    or proof.get('owner') != 'hc:'+target['session']+'#'+worker['pane']):
                raise ValueError('managed hc proof is for another route/namespace/worker')
        elif (proof.get('session') != target['session'] or proof.get('socket') != target['socket_or_core']
                or proof.get('pane_id') != worker.get('native_pane')):
            raise ValueError('managed Herdr proof is for another worker/endpoint')
    if expected is not None and snapshot_identity(expected) != snapshot_identity(worker):
        raise ValueError('worker native/process identity changed during authorization')
    return worker


def receipt_adapter(target):
    """Pure receipt decoder; never supplies authority to a native operation."""
    backend = Herdr.__new__(Herdr) if target['route'] == 'herdr1' else Hc.__new__(Hc)
    backend.target = target
    if isinstance(backend, Herdr):
        backend.machine = target['machine_id']
    return backend


def read_reference(root, reference, expected):
    if not isinstance(reference, dict) or reference.get('path') != str(expected):
        raise ValueError('authority reference is not the expected contained regular file')
    path = Path(reference['path'])
    if not path.is_relative_to(Path(root).absolute()):
        raise ValueError('foreign authority path')
    raw = read_bytes(path)
    if hashlib.sha256(raw).hexdigest() != reference.get('sha256'):
        raise ValueError('authority receipt hash changed')
    return json.loads(raw)


def helper_authority(root, task):
    attempt = task['attempts'][-1]
    member = attempt.get('placement')
    if member is not None:
        # Damaged placed records never downgrade into legacy attestations.
        validate_record(root, receipt_adapter(member['target']), member)
    explicit = attempt.get('helper_authority')
    if explicit:
        expected = Path(root) / task['id'] / ('helper-authority-'+str(attempt['number'])) / (explicit['id']+'.json')
        body = read_reference(root, explicit, expected)
        source, reference = 'attestation', explicit
    elif member is not None:
        expected = Path(root) / task['id'] / ('placement-'+str(attempt['number'])) / (member['allocation_id']+'-authority.json')
        reference = member.get('controller_authority')
        body = read_reference(root, reference, expected)
        source = 'placement'
        if (attempt.get('creator_owner') != task['owner'] or attempt.get('owner_epoch') != owner_epoch(task)
                or member.get('creator_owner') != task['owner']):
            raise ValueError('implicit helper authority does not survive handoff')
    else:
        raise ValueError('legacy worker needs a current controller helper-delegate attestation')
    if (body.get('version') != 1 or body.get('purpose') not in {'helper-allocation','worker-allocation'}
            or body.get('task_id') != task['id'] or body.get('attempt') != attempt['number']
            or body.get('nonce') != attempt['nonce'] or body.get('issuer_owner') != task['owner']
            or body.get('owner_epoch') != owner_epoch(task)
            or body.get('group_key') != group_key(task['owner'], body['target'])
            or body.get('controller', {}).get('owner') != task['owner']):
        raise ValueError('helper authority task/attempt/nonce/owner/epoch/target binding changed')
    if source == 'attestation':
        if body.get('allowed_operations') != ['helper-open','helper']:
            raise ValueError('attestation has invalid helper-only operations')
        if member is not None and body.get('worker_receipt') != {
                'path':member['creation_receipt'], 'sha256':member['creation_sha256']}:
            raise ValueError('attestation refers to another worker creation receipt')
    return source, reference, body


def requested_target(task, args, authority=None):
    attempt = task['attempts'][-1]
    route = 'hc' if getattr(args, 'hc_session', None) else 'herdr1'
    session = args.hc_session if route == 'hc' else args.herdr_session
    machine = getattr(args, 'machine', None)
    if authority:
        target = authority['target']
    elif attempt.get('placement') is not None:
        target = attempt['placement']['target']
    elif route == 'hc':
        if 'HC_SOCKET' in os.environ:
            raise ValueError('HC_SOCKET override is forbidden')
        status = native(['hc','server','status','--json'], env=dict(os.environ, HC_SESSION=session))
        target = dict(route=route,session=session,socket_or_core=status['core']['id'],machine_id=None)
    else:
        target = dict(route=route,session=session,
                      socket_or_core=local_owner(task['owner'], owner_host()).rpartition('#')[0],machine_id=machine)
    if (route != target['route'] or session != target['session'] or machine != target['machine_id']):
        raise ValueError('requested helper target differs from recorded authority')
    if ('herdr1' if attempt.get('route','herdr') == 'herdr' else attempt['route']) != route:
        raise ValueError('helper target route differs from its worker')
    return target


class HelperAuthorization:
    """Separate actual caller evidence from controller identity and authority."""
    def __init__(self, root, task, args, action, caller, controller, worker, target,
                 source, reference=None, body=None, delegated=False):
        self.root, self.args, self.action = root, args, action
        self.task_id, self.attempt = task['id'], task['attempts'][-1]['number']
        self.nonce, self.owner, self.epoch = task['attempts'][-1]['nonce'], task['owner'], owner_epoch(task)
        self.caller, self.controller, self.worker_native, self.target = caller, controller, worker, target
        member=task['attempts'][-1].get('placement') if worker is not None else None
        self.worker_receipt=(dict(path=member['creation_receipt'],sha256=member['creation_sha256'],
            allocation_id=member['allocation_id'],group_key=member['group_key'],generation=member['generation'])
            if member else None)
        self.authority_source, self.reference, self.body = source, reference, body
        self.delegated, self.native_calls = delegated, 0

    def recheck(self):
        task = ledger_task(self.root, self.task_id)
        attempt = task['attempts'][-1]
        if (task['owner'] != self.owner or owner_epoch(task) != self.epoch
                or attempt['number'] != self.attempt or attempt['nonce'] != self.nonce):
            raise ValueError('helper authority changed before native mutation')
        current_attempt(task, self.args, required=self.delegated)
        if self.delegated:
            source, reference, body = helper_authority(self.root, task)
            if source != self.authority_source or reference != self.reference or body != self.body:
                raise ValueError('active helper authority was replaced')
        controller = controller_identity(self.target, self.owner)
        same_controller(self.controller, controller)
        if self.worker_native is not None:
            worker = native_identity(self.target, attempt['pane'])
            verify_attempt_worker(self.root, task, worker, self.target,
                                  expected=self.worker_native,allow_recovery=self.authority_source=='attestation')
        return task

    def audit(self):
        identity = secrets.token_hex(16)
        path = Path(self.root)/self.task_id/('helper-audits-'+str(self.attempt))/(identity+'.json')
        body = dict(version=1, purpose='helper-caller-audit', task_id=self.task_id,
            attempt=self.attempt, action=self.action, caller=self.caller,
            controller=self.controller, worker=self.worker_native, worker_receipt=self.worker_receipt, target=self.target,
            authority_source=self.authority_source, authority_reference=self.reference,
            owner_epoch=self.epoch)
        write_json(path, body, exclusive=True)
        return dict(path=str(path),sha256=hashlib.sha256(read_bytes(path)).hexdigest())


def authorize_helper_caller(root, task, args, action):
    if action not in {'helper-open','helper'}:
        raise ValueError('worker delegation is limited to helper allocation and registration')
    if getattr(args,'owner',None) != task['owner']:
        raise ValueError('helper owner must be the current supervising controller')
    if not task.get('attempts'):
        raise ValueError('helper needs a current attempt')
    attempt = task['attempts'][-1]
    if getattr(args,'attempt_number',None) is not None or getattr(args,'nonce',None) is not None:
        current_attempt(task,args,required=False)
    if action == 'helper' and not getattr(args,'herdr_session',None) and not getattr(args,'hc_session',None):
        from types import SimpleNamespace
        recorded = (attempt.get('placement') or {}).get('target')
        if attempt.get('helper_authority'):
            _,_,body = helper_authority(root,task)
            recorded = body['target']
        if recorded is None:
            proof = resolve_helper_caller(getattr(args,'caller_proof','resolve'))
            if proof_owner(proof) != task['owner']:
                raise ValueError('legacy worker registration needs a current controller attestation')
            values = vars(args).copy()
            values.update(herdr_session=proof.get('session') if proof.get('method') != 'hc-foreground-ancestry' else None,
                          hc_session=proof.get('server') if proof.get('method') == 'hc-foreground-ancestry' else None,
                          machine=None)
            return adapter(task['owner'],SimpleNamespace(**values),proof=proof),None
        values = vars(args).copy()
        values.update(herdr_session=recorded['session'] if recorded['route']=='herdr1' else None,
                      hc_session=recorded['session'] if recorded['route']=='hc' else None,
                      machine=recorded['machine_id'])
        args = SimpleNamespace(**values)
    source = reference = body = None
    # Read recorded authority before the resolver where it exists, so native
    # observations straddle the allocator-owned proof invocation.
    if attempt.get('placement') is not None or attempt.get('helper_authority'):
        try:
            source, reference, body = helper_authority(root, task)
        except ValueError:
            # Controllers retain their original helper path; workers cannot
            # use a damaged/missing authority. The proof below selects the path.
            source = 'unusable'
    target = requested_target(task, args, body)
    if target['route']=='hc' and '/' in (attempt.get('pane') or ''):
        raise ValueError('remote hc helper allocation is outside the local allocator contract')
    if getattr(args, 'caller_proof', 'resolve') == 'visual' and target['route'] == 'hc':
        raise ValueError('hc helper authentication does not accept visual proof')
    controller_before = worker_before = None
    if not target['machine_id']:
        controller_before = controller_identity(target, task['owner'])
        if attempt.get('pane'):
            worker_before = native_identity(target, attempt['pane'])
    proof = resolve_helper_caller(getattr(args, 'caller_proof', 'resolve'))
    if proof_owner(proof) == task['owner']:
        current_attempt(task, args, required=False)
        backend = adapter(task['owner'], args, proof=proof)
        if target['machine_id']:
            # Controller-only saved-machine allocation keeps the original
            # target/caller path; no worker proof is forwarded.
            return backend, None
        after = controller_identity(target, task['owner'])
        same_controller(controller_before, after)
        context = HelperAuthorization(root,task,args,action,proof,after,None,target,'controller')
        backend.authorization = context
        return backend, context
    current_attempt(task, args, required=True)
    if getattr(args, 'ordinal', None) is None and action == 'helper-open':
        raise ValueError('a worker must supply an explicit helper ordinal')
    if target['machine_id'] or '/' in (attempt.get('pane') or ''):
        raise ValueError('remote worker proof forwarding is not authorized')
    if source in {None,'unusable'}:
        # Re-run validation to expose the exact missing/damaged receipt.
        source, reference, body = helper_authority(root, task)
    if source == 'attestation':
        if snapshot_identity(body['worker']) != snapshot_identity(worker_before):
            raise ValueError('worker differs from current controller attestation')
    process_epoch=attempt.get('helper_native_epoch')
    if source == 'placement' and process_epoch is not None:
        if (process_epoch.get('owner_epoch') != owner_epoch(task)
                or process_epoch.get('worker_receipt_sha256') != attempt['placement']['creation_sha256']
                or process_epoch.get('worker') != snapshot_identity(worker_before)):
            raise ValueError('implicit helper process authority was replaced; controller attestation required')
    verify_attempt_worker(root, task, worker_before, target, proof,allow_recovery=source=='attestation')
    after = native_identity(target, attempt['pane'])
    verify_attempt_worker(root, task, after, target, proof, worker_before,allow_recovery=source=='attestation')
    controller_after = controller_identity(target, task['owner'])
    same_controller(controller_before, controller_after)
    same_controller(body['controller'], controller_after)
    if (attempt.get('placement') or {}).get('workspace_id') is not None and controller_after.get('workspace_id') == (attempt.get('placement') or {}).get('workspace_id'):
        raise ValueError('controller is inside the worker group')
    context = HelperAuthorization(root,task,args,action,proof,controller_after,after,target,
                                   source,reference,body,delegated=True)
    context.recheck()
    return delegated_adapter(context), context


def issue_helper_authority(root, task, args):
    if args.owner != task['owner']:
        raise ValueError('only the current controller may attest a worker')
    attempt = current_attempt(task, args)
    if not attempt.get('pane'):
        raise ValueError('controller attestation requires a bound worker')
    target = requested_target(task, args)
    if target['machine_id'] or '/' in attempt['pane']:
        raise ValueError('this build does not issue remote proof attestations')
    if getattr(args, 'caller_proof', 'resolve') == 'visual' and target['route'] == 'hc':
        raise ValueError('hc attestation does not accept visual proof')
    controller_before = controller_identity(target, task['owner'])
    worker_before = native_identity(target, attempt['pane'])
    proof = resolve_helper_caller(getattr(args, 'caller_proof', 'resolve'))
    if proof_owner(proof) != task['owner']:
        raise ValueError('only the verified controller may issue helper-delegate authority')
    adapter(task['owner'], args, proof=proof)
    verify_attempt_worker(root, task, worker_before, target,allow_recovery=True)
    worker_after = native_identity(target, attempt['pane'])
    verify_attempt_worker(root,task,worker_after,target,expected=worker_before,allow_recovery=True)
    controller_after = controller_identity(target,task['owner'])
    same_controller(controller_before,controller_after)
    identity = secrets.token_hex(16)
    body = dict(version=1,purpose='helper-allocation',id=identity,issued_at=datetime.now(timezone.utc).isoformat(),
        task_id=task['id'],attempt=attempt['number'],nonce=attempt['nonce'],issuer_owner=task['owner'],
        issuer_method=proof.get('method'),controller=controller_after,worker=worker_after,target=target,
        owner_epoch=owner_epoch(task),group_key=group_key(task['owner'],target),
        allowed_operations=['helper-open','helper'],scope=task.get('scope'),
        brief=str(Path(root)/task['id']/('brief-'+str(attempt['number'])+'.md')),
        historical={key:attempt.get(key) for key in ('terminal_id','core_id','created_ms','native_session','observed_session')},
        recipes={})
    body['historical_presence']={key:attempt.get(key) is not None for key in body['historical']}
    known_session=attempt.get('native_session') or attempt.get('observed_session')
    if known_session:
        live_session=worker_after.get('foreground',{}).get('native_session') or worker_after.get('launch',{}).get('native_session')
        if live_session != known_session:
            raise ValueError('recorded conversation UUID cannot be corroborated by native process evidence; controller allocation remains available')
    member = attempt.get('placement')
    if member:
        body['worker_receipt'] = dict(path=member['creation_receipt'],sha256=member['creation_sha256'])
    path = getattr(args,'launch_file',None)
    if path:
        if not args.ordinal or args.kind == 'shell' or not args.agent_name:
            raise ValueError('agent recipe approval requires ordinal, explicit kind and agent name')
        path = Path(path)
        if not path.is_absolute() or not path.is_relative_to(Path(root)/task['id']):
            raise ValueError('controller-prepared recipe must be inside this task directory')
        raw = read_bytes(path)
        recipe = json.loads(raw)
        if (not isinstance(recipe.get('argv'),list) or not recipe['argv']
                or recipe.get('cwd') != task['cwd'] or not isinstance(recipe.get('env_set'),dict)
                or not isinstance(recipe.get('env_unset'),list)
                or not any(Path(arg).name == args.kind for arg in recipe['argv'])):
            raise ValueError('controller-prepared helper recipe is invalid')
        body['recipes'][str(args.ordinal)] = dict(path=str(path),sha256=hashlib.sha256(raw).hexdigest(),
            kind=args.kind,agent_name=args.agent_name)
    body['worker_sha256']=hashlib.sha256(compact(worker_after).encode()).hexdigest()
    body['controller_sha256']=hashlib.sha256(compact(controller_after).encode()).hexdigest()
    output = Path(root)/task['id']/('helper-authority-'+str(attempt['number']))/(identity+'.json')
    write_json(output,body,exclusive=True)
    reference = dict(id=identity,path=str(output),sha256=hashlib.sha256(read_bytes(output)).hexdigest())
    attempt['helper_authority'] = reference
    return reference


def delegated_adapter(context):
    if not isinstance(context, HelperAuthorization) or not context.delegated:
        raise ValueError('only helper authorization constructs a delegated context')
    target = context.target
    backend = receipt_adapter(target)
    backend.owner = context.owner
    backend.proof = context.caller
    backend.controller = context.controller.get('native_pane',context.controller['pane'])
    backend.authorization = context
    backend.controller_cwd = context.controller.get('cwd')
    if isinstance(backend, Herdr):
        backend.prefix = ['herdr','--session',target['session']]
    else:
        backend.env = dict(os.environ,HC_SESSION=target['session'])
    return backend


class Connect:
    """One bounded newline JSON-RPC connection; no framed mode or reconnect."""
    def __init__(self, session, env):
        self.session, self.env = session, env
        self.process = None

    def __enter__(self):
        self.errors = tempfile.TemporaryFile()
        self.process = subprocess.Popen(['hc', 'connect', '--session', self.session],
            env=self.env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self.errors)
        self.deadline = time.monotonic() + 10
        self.buffer, self.total, self.pending = b'', 0, set()
        os.set_blocking(self.process.stdin.fileno(), False)
        os.set_blocking(self.process.stdout.fileno(), False)
        return self

    def request(self, method, params):
        identifier = secrets.token_hex(12)
        self.pending.add(identifier)
        payload = (compact(dict(jsonrpc='2.0', id=identifier, method=method, params=params))+'\n').encode()
        with selectors.DefaultSelector() as poll:
            poll.register(self.process.stdin, selectors.EVENT_WRITE)
            poll.register(self.process.stdout, selectors.EVENT_READ)
            while time.monotonic() < self.deadline:
                while b'\n' in self.buffer:
                    line, self.buffer = self.buffer.split(b'\n', 1)
                    response = json.loads(line)
                    response_id = response.get('id')
                    if response_id not in self.pending:
                        raise ValueError('unexpected document response identity')
                    self.pending.remove(response_id)
                    if response_id != identifier:
                        continue
                    if 'error' in response:
                        error = response['error']
                        if error.get('data', {}).get('kind') == 'conflict':
                            raise Conflict('conflict')
                        raise ValueError('document RPC refused: '+compact(error))
                    return response['result']
                for key, _ in poll.select(max(0, self.deadline-time.monotonic())):
                    if key.fileobj is self.process.stdin:
                        count = os.write(key.fd, payload[:65536])
                        payload = payload[count:]
                        if not payload:
                            poll.unregister(key.fileobj)
                    else:
                        chunk = os.read(key.fd, 65536)
                        if not chunk:
                            raise ValueError('document transport closed; stop mutations')
                        if len(self.buffer) + len(chunk) > LIMIT:
                            raise ValueError('document response exceeds 2 MiB')
                        self.buffer += chunk
        raise TimeoutError('document connection exceeded ten seconds')

    def __exit__(self, *error):
        if self.process:
            self.process.stdin.close()
            self.process.terminate()
            try:
                self.process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=1)
            self.process.stdout.close()
            self.errors.close()


def leaves(value):
    """Read terminal locations without reducing or rewriting unrelated trees."""
    found = []
    if isinstance(value, dict):
        content = value.get('content')
        if isinstance(content, dict) and isinstance(content.get('terminal'), str):
            found.append((value.get('id'), content['terminal']))
        for key, child in value.items():
            if key != 'content':
                found.extend(leaves(child))
    elif isinstance(value, list):
        for child in value:
            found.extend(leaves(child))
    return found


def document_shape(value):
    if value is None:
        return {'spaces': []}
    if len(compact(value).encode()) > DOC_LIMIT:
        raise ValueError('document exceeds 1 MiB')
    if not isinstance(value, dict) or not isinstance(value.get('spaces'), list):
        raise ValueError('unreadable herdr-app document shape')
    space_ids, tab_ids, terminals = set(), set(), set()
    for space in value['spaces']:
        if (not isinstance(space, dict) or not isinstance(space.get('id'), str)
                or space['id'] in space_ids or not isinstance(space.get('tabs'), list)):
            raise ValueError('ambiguous document space')
        space_ids.add(space['id'])
        for tab in space['tabs']:
            if (not isinstance(tab, dict) or not isinstance(tab.get('id'), str)
                    or tab['id'] in tab_ids or not isinstance(tab.get('root'), dict)):
                raise ValueError('ambiguous document tab')
            tab_ids.add(tab['id'])
            for _, address in leaves(tab['root']):
                if address in terminals:
                    raise ValueError('duplicate terminal in document')
                terminals.add(address)
    return copy.deepcopy(value)


def empty_tab(tab):
    """A tab whose row lost its only leaf: the tab stayed in the document, the pane did not (review N2)."""
    root = tab.get('root')
    return isinstance(root, dict) and root.get('type') == 'row' and root.get('children') == []


def owned_tab(tab):
    root = tab.get('root', {})
    children = root.get('children', [])
    if (root.get('type') != 'row' or len(children) != 1
            or children[0].get('type') != 'block'
            or set(children[0].get('content', {})) != {'terminal'}
            or not isinstance(children[0].get('id'), str)):
        raise ValueError('foreign/mod/split/unrecognized tree in owned space')
    return children[0]['id'], children[0]['content']['terminal']


class Herdr:
    def __init__(self, owner, session, machine, proof):
        self.owner, self.proof, self.machine = owner, proof, machine
        socket, _, pane = local_owner(owner, owner_host()).rpartition('#')
        if machine:
            profiles = native(['herdr', 'machine', 'list', '--json'])
            profile = [p for p in profiles if p.get('id') == machine and p.get('enabled')]
            if len(profile) != 1 or profile[0].get('session') != session:
                raise ValueError('saved machine ID/session does not match target')
            self.prefix = ['herdr', '--machine', machine]
            endpoint = 'machine:'+machine
        else:
            if (proof.get('socket') != socket or proof.get('pane_id') != pane
                    or proof.get('session') != session):
                raise ValueError('Herdr target differs from caller proof')
            self.prefix = ['herdr', '--session', session]
            endpoint = socket
        self.target = dict(route='herdr1', session=session, socket_or_core=endpoint, machine_id=machine)
        self.controller = pane if not machine else None

    def call(self, *args, raw=False, timeout=10):
        if timeout == 10:
            return native([*self.prefix, *args], raw=raw)
        return native([*self.prefix, *args], raw=raw, timeout=timeout)

    def inventory(self):
        status = self.call('status', 'server', raw=True)
        if not self.machine and ('socket: '+self.target['socket_or_core']) not in status.splitlines():
            raise ValueError('Herdr session does not resolve to owner socket')
        spaces, panes = {}, {}
        for workspace in self.call('workspace', 'list')['result']['workspaces']:
            wid = workspace['workspace_id']
            if wid in spaces:
                raise ValueError('duplicate native workspace')
            tabs = self.call('tab', 'list', '--workspace', wid)['result']['tabs']
            items = self.call('pane', 'list', '--workspace', wid)['result']['panes']
            tab_ids=[tab['tab_id'] for tab in tabs]
            if len(tab_ids)!=len(set(tab_ids)) or {pane.get('tab_id') for pane in items}!=set(tab_ids):
                raise ValueError('incomplete/ambiguous workspace tab/pane inventory')
            spaces[wid] = dict(native=workspace, tabs=tabs, panes=items)
            for item in items:
                if item['pane_id'] in panes:
                    raise ValueError('ambiguous native pane inventory')
                item = dict(item, workspace_id=wid)
                panes[item['pane_id']] = item
        if self.controller and self.controller not in panes:
            raise ValueError('verified controller pane is absent')
        return dict(spaces=spaces, panes=panes)

    def create_group(self, group, cwd):
        try:self.before_mutation()
        except ValueError as error:raise NativeRejected(str(error),pre_dispatch=True) from error
        return self.call('workspace', 'create', '--cwd', cwd, '--label', group['name'], '--no-focus')

    def create_member(self, group, member, cwd, recipe):
        args = ['tab', 'create', '--workspace', group['workspace_id'], '--cwd', cwd,
                '--label', member['label'], '--no-focus']
        for key, value in (recipe or {}).get('env_set', {}).items():
            args += ['--env', key+'='+value]
        try:self.before_mutation()
        except ValueError as error:raise NativeRejected(str(error),pre_dispatch=True) from error
        return self.call(*args)

    def before_mutation(self):
        recheck = getattr(self, 'dispatch_recheck', None)
        if recheck:
            recheck()
        context = getattr(self,'authorization',None)
        if context:
            context.recheck()
            context.native_calls += 1

    def identities(self, response, member):
        data = response['result']
        pane = data['root_pane']
        pid = pane['pane_id']
        return dict(workspace_id=data['workspace']['workspace_id'] if 'workspace' in data else pane['workspace_id'],
                    tab_id=data['tab']['tab_id'], pane=('machine:'+self.machine+'#'+pid if self.machine else pid),
                    native_pane=pid, terminal_id=pane['terminal_id'], created_ms=None)

    def locate(self, member, inventory):
        old = member.get('native_pane', member.get('pane'))
        item = inventory['panes'].get(old)
        if item is not None and item.get('terminal_id') == member.get('terminal_id'):
            return item
        if member.get('role')=='anchor':
            anchors=[p for p in inventory['panes'].values() if p.get('terminal_id')==member.get('terminal_id')]
            if len(anchors)==1: return anchors[0]
            if len(anchors)>1: raise ValueError('ambiguous anchor terminal identity')
        found = [p for p in inventory['panes'].values() if p.get('terminal_id') == member.get('terminal_id')
                 and p.get('name') == member.get('observed_agent_name',member.get('agent_name'))
                 and p.get('agent') == member.get('observed_kind',member.get('kind'))]
        if len(found) == 1:
            return found[0]
        if item is not None or found or any(p.get('terminal_id')==member.get('terminal_id') or
                (p.get('name') == member.get('observed_agent_name',member.get('agent_name'))
                and p.get('agent') == member.get('observed_kind',member.get('kind'))) for p in inventory['panes'].values()):
            raise ValueError('replaced or ambiguous terminal identity')
        return None

    def anchor_ok(self, anchor, item, check_agent=True):
        if check_agent and item.get('agent'):
            raise ValueError('live_agent')
        if (item.get('terminal_id') != anchor.get('terminal_id')
                or item.get('pane_id') != anchor.get('native_pane')
                or item.get('tab_id') != anchor.get('tab_id')
                or item.get('workspace_id') != anchor.get('workspace_id')):
            raise ValueError('anchor identity or placement changed')
        process = self.call('pane', 'process-info', '--pane', item['pane_id'])['result']['process_info']
        foreground = process.get('foreground_processes')
        if (not isinstance(foreground, list) or len(foreground) != 1
                or not process.get('shell_pid') or foreground[0].get('pid') != process['shell_pid']
                or Path(foreground[0].get('argv', [''])[0]).name not in {'sh', 'bash', 'zsh', 'fish', 'nu'}):
            raise ValueError('anchor foreground is not an unused shell')

    def publish(self, group, member):
        return None


class Hc:
    def __init__(self, owner, session, machine, proof):
        if 'HC_SOCKET' in os.environ:
            raise ValueError('HC_SOCKET override is forbidden')
        self.owner, self.proof = owner, proof
        if (machine or proof.get('server') != session
                or local_owner(owner, owner_host()) != 'hc:'+session+'#'+str(proof.get('terminal_id'))):
            raise ValueError('hc namespace/controller differs from caller proof')
        self.env = dict(os.environ, HC_SESSION=session)
        self.controller = proof['terminal_id']
        status = self.call('server', 'status', '--json')
        self.target = dict(route='hc', session=session, socket_or_core=status['core']['id'], machine_id=None)
        self.check_core()

    def call(self, *args):
        return native(['hc', *args], env=self.env)

    def check_core(self):
        if self.call('server', 'status', '--json')['core']['id'] != self.target['socket_or_core']:
            raise ValueError('hc core was replaced')
        controller = self.call('get', '--json', self.controller)
        if controller.get('address') != self.controller or controller.get('state') != 'live':
            raise ValueError('hc controller is gone')

    def connect(self):
        return Connect(self.target['session'], self.env)

    def attest_connection(self, connection):
        hello = connection.request('hello', {})
        controller = connection.request('terminal.get', {'terminal': self.controller})
        if (hello['core']['id'] != self.target['socket_or_core']
                or controller.get('address') != self.controller or controller.get('state') != 'live'):
            raise ValueError('document connection changed core/controller')

    def inventory(self):
        self.check_core()
        listed = self.call('ls', '--all', '--json')
        if listed.get('hidden_finished') != 0 or any(m.get('state') != 'connected' for m in listed.get('machines', [])):
            raise ValueError('incomplete hc discovery')
        terminals = {}
        for terminal in listed['terminals']:
            address = terminal['address']
            if '/' in address:
                continue
            if address in terminals:
                raise ValueError('duplicate native terminal')
            detail = self.call('get', '--json', address)
            if (detail.get('address') != address or type(detail.get('created_ms')) is not int
                    or not isinstance(detail.get('labels'), dict) or detail.get('state') != terminal.get('state')):
                raise ValueError('incomplete or changed hc native terminal inventory')
            terminals[address] = detail
        if self.controller not in terminals:
            raise ValueError('verified controller is absent from complete terminal inventory')
        with self.connect() as connection:
            self.attest_connection(connection)
            doc = connection.request('doc.get', {'name': 'herdr-app'})
        value = document_shape(doc['value'])
        spaces, panes = {}, {}
        for space in value['spaces']:
            spaces[space['id']] = dict(native=space, tabs=space['tabs'], panes=[])
            for tab in space['tabs']:
                for pid, address in leaves(tab['root']):
                    terminal = terminals.get(address, {})
                    item = dict(terminal, pane_id=address, terminal_id=address,
                                workspace_id=space['id'], tab_id=tab['id'], doc_pane=pid)
                    spaces[space['id']]['panes'].append(item)
                    panes[address] = item
        return dict(spaces=spaces, panes=panes, terminals=terminals, document=value)

    def run(self, group, member, cwd, recipe):
        try:self.check_core()
        except ValueError as error:raise NativeRejected(str(error),pre_dispatch=True) from error
        labels = self.labels(group, member)
        member['labels'] = labels
        args = ['run', '--json', '--bg', '--name', member['agent_name'], '--cwd', cwd,
                '--parent', self.controller, '--outlive-parent', '--no-notify']
        for key, value in labels.items():
            args += ['--label', key+'='+value]
        if recipe:
            command = ['/usr/bin/env']
            for key in recipe['env_unset']:
                command += ['-u', key]
            command += [key+'='+value for key, value in recipe['env_set'].items()]
            args += ['--', *command, *recipe['argv']]
        try:self.before_mutation()
        except ValueError as error:raise NativeRejected(str(error),pre_dispatch=True) from error
        response = self.call(*args)
        return response

    def before_mutation(self):
        recheck = getattr(self, 'dispatch_recheck', None)
        if recheck:
            recheck()
        context = getattr(self,'authorization',None)
        if context:
            context.recheck()
            context.native_calls += 1

    def labels(self, group, member):
        labels = {'herdr.space': group['workspace_id'], 'herdr.tab': member['tab_id'], 'cos.owner': group['key']}
        labels.update({'cos.role': 'anchor'} if member['role'] == 'anchor' else {'cos.allocation': member['allocation_id']})
        if member['role'] != 'anchor' and member.get('task_id'):
            labels['cos.task'] = member['task_id']
        return labels

    def controller_title(self):
        """The controller terminal's title as hc get reports it, or None."""
        title = self.call('get', '--json', self.controller).get('title')
        return title if isinstance(title, str) else None

    def create_group(self, group, cwd):
        return self.run(group, group['anchor'], cwd, None)

    def create_member(self, group, member, cwd, recipe):
        return self.run(group, member, cwd, recipe)

    def capture_identity(self, response, member):
        address=response.get('address')
        if not isinstance(address,str) or not re.fullmatch(r't[0-9a-z]+',address):
            raise ValueError('native run returned an invalid local address')
        path=Path(member['creation_receipt']).with_suffix('.native.json')
        if not member.get('native_receipt'):
            if path.exists():
                raw=read_bytes(path)
                member.update(native_receipt=str(path),native_sha256=hashlib.sha256(raw).hexdigest())
            else:
                self.check_core()
                item=self.call('get','--json',address)
                if type(item.get('created_ms')) is not int or not item.get('pid'):
                    raise ValueError('native creation readback lacks process/creation identity')
                probe=dict(member,pane=address,created_ms=item['created_ms'],parent=member['expected_parent'],
                           core_id=self.target['socket_or_core'])
                item=self.verify_terminal(probe)
                deadline=time.monotonic()+2
                while member.get('role')=='anchor' and not (item.get('foreground') or {}).get('pid'):
                    if time.monotonic()>=deadline:
                        raise ValueError('incomplete anchor foreground readback')
                    time.sleep(.05)
                    item=self.verify_terminal(probe)
                member['native_receipt'],member['native_sha256']=receipt(path,item)
        return self.identities(response,member)

    def creation_facts(self, response, member):
        path=Path(member['creation_receipt']).with_suffix('.native.json')
        if member.get('native_receipt')!=str(path):
            raise ValueError('native readback receipt belongs to another allocation')
        item=check_receipt(dict(creation_receipt=str(path),creation_sha256=member.get('native_sha256')))
        if (response.get('address')!=item.get('address') or response.get('name')!=item.get('name')
                or response.get('cwd')!=item.get('cwd') or response.get('state')!='live'):
            raise ValueError('run acknowledgement and native readback disagree')
        for field in ('created_ms','labels','notify','parent','argv','pid','die_with_parent'):
            if field in response and response[field]!=item.get(field):
                raise ValueError('detailed run acknowledgement and native readback disagree')
        return item

    def identities(self, response, member):
        response=self.creation_facts(response,member)
        return dict(workspace_id=response['labels']['herdr.space'], tab_id=response['labels']['herdr.tab'],
                    pane=response['address'], terminal_id=response['address'],
                    core_id=self.target['socket_or_core'], created_ms=response['created_ms'],
                    pid=response.get('pid'), labels=member['labels'], parent=response.get('parent'))

    def verify_terminal(self, member):
        self.check_core()
        item = self.call('get', '--json', member['pane'])
        if (item.get('address') != member['pane'] or item.get('created_ms') != member['created_ms']
                or any(item.get('labels', {}).get(key) != value for key, value in member['labels'].items())
                or item.get('notify') is not False
                or member.get('core_id') != self.target['socket_or_core']
                or item.get('parent') != member.get('parent') or item.get('parent') != member.get('expected_parent')
                or item.get('name') != member.get('agent_name') or item.get('cwd') != member.get('cwd')
                or (member.get('expected_argv') is not None and item.get('argv') != member['expected_argv'])
                or item.get('die_with_parent') is not False):
            raise ValueError('hc native identity/labels/notification differs from receipt')
        return item

    def locate(self, member, inventory):
        item = inventory['terminals'].get(member.get('pane'))
        if item is None or item.get('state') == 'finished':
            return None
        item = self.verify_terminal(member)
        location = inventory['panes'].get(member['pane'])
        return dict(item, pane_id=member['pane'], terminal_id=member['pane'],
                    workspace_id=location.get('workspace_id') if location else None,
                    tab_id=location.get('tab_id') if location else None,
                    doc_pane=location.get('doc_pane') if location else None)

    def anchor_ok(self, anchor, item, check_agent=True):
        if check_agent and (item.get('reported') or item.get('status') is not None):
            raise ValueError('live_agent')
        response = self.creation_facts(check_receipt(anchor),anchor)
        if (item.get('state') != 'live' or item.get('argv') != response.get('argv')
                or not item.get('argv') or Path(item['argv'][0]).name not in {'sh', 'bash', 'zsh', 'fish', 'nu'}
                or not item.get('pid') or item.get('foreground', {}).get('pid') != item.get('pid')
                or Path(item.get('foreground', {}).get('program') or item.get('foreground', {}).get('argv', [''])[0]).name not in {'sh', 'bash', 'zsh', 'fish', 'nu'}
                or item.get('workspace_id') != anchor['workspace_id'] or item.get('tab_id') != anchor['tab_id']):
            raise ValueError('anchor shell/foreground/location changed')

    def intent(self, value, group, member):
        value = document_shape(value)
        known = {m.get('pane'): m for m in [group['anchor'], *group['members']] if m.get('pane')}
        spaces = [s for s in value['spaces'] if s['id'] == group['workspace_id']]
        if not spaces:
            if any(tab.get('id') == member['tab_id'] for s in value['spaces'] for tab in s['tabs']):
                raise ValueError('foreign tab ID collision')
            space = dict(id=group['workspace_id'], name=space_name(group), folder=group['cwd'], tabs=[])
            value['spaces'].append(space)
        else:
            space = spaces[0]
        receipted_tabs = {m.get('tab_id') for m in known.values()}
        for tab in space['tabs']:
            if empty_tab(tab) and tab['id'] in receipted_tabs:
                continue  # an own tab that lost its pane; its own publication refills it
            pid, address = owned_tab(tab)
            existing = known.get(address)
            if not existing or existing['tab_id'] != tab['id']:
                raise ValueError('foreign/unreceipted terminal in owned space')
            self.verify_terminal(existing)
        if any(address == self.controller for _, address in leaves(space)):
            raise ValueError('controller space is forbidden')
        locations = [(s, t, pid) for s in value['spaces'] for t in s['tabs']
                     for pid, address in leaves(t['root']) if address == member['pane']]
        if locations:
            actual_space, tab, pid = locations[0]
            if actual_space['id'] != space['id'] or tab['id'] != member['tab_id']:
                raise ValueError('terminal was moved; never relocate it')
            tab['name'] = member['label']
            member['doc_pane'] = pid
        else:
            leaf = dict(id=member['doc_pane'], type='block', content=dict(terminal=member['pane']))
            emptied = [t for t in space['tabs'] if t['id'] == member['tab_id'] and empty_tab(t)]
            if emptied:
                emptied[0]['root']['children'] = [leaf]
                emptied[0]['name'] = member['label']
            elif any(t['id'] == member['tab_id'] for s in value['spaces'] for t in s['tabs']):
                raise ValueError('tab ID holds a different terminal')
            else:
                space['tabs'].append(dict(id=member['tab_id'], name=member['label'],
                                          root=dict(id=member['tab_id'], type='row', children=[leaf])))
        space['name'] = space_name(group)
        if len(compact(value).encode()) > DOC_LIMIT:
            raise ValueError('document exceeds 1 MiB')
        return value

    def publish(self, group, member):
        self.verify_terminal(member)
        for attempt in range(3):
            with self.connect() as reader:
                self.attest_connection(reader)
                current = reader.request('doc.get', {'name': 'herdr-app'})
            candidate = self.intent(current['value'], group, member)
            self.before_mutation()
            # A connection has one short deadline. The slow rechecks above run outside it, so they
            # cannot use up the time of the write; the version still refuses a document that changed.
            with self.connect() as connection:
                self.attest_connection(connection)
                try:
                    result = connection.request('doc.set', dict(name='herdr-app',
                        version=current['version'], value=candidate))
                    actual = connection.request('doc.get', {'name': 'herdr-app'})
                    if self.intent(actual['value'], group, member) != actual['value']:
                        raise ValueError('publication readback differs from intent')
                    return result
                except Conflict:
                    continue
                except TimeoutError:
                    # Read-only reconciliation may use a new bounded connection, never another run/set.
                    with self.connect() as readback:
                        self.attest_connection(readback)
                        actual = readback.request('doc.get', {'name': 'herdr-app'})
                    if self.intent(actual['value'], group, member) == actual['value']:
                        return dict(version=actual['version'], reconciled=True)
                    raise ValueError('publication timeout; intent is ambiguous')
        raise ValueError('third document conflict; publication is ambiguous')

    def prune_check(self, member, finished=True):
        """prune_finished's refusals about the terminal itself. tasks.py retirable passes finished=False:
        retire-worker.sh kills a live worker before it prunes."""
        if member.get('role') == 'anchor':
            raise ValueError('anchors are retained and never retired')
        terminal=self.verify_terminal(member)
        if finished and terminal.get('state') != 'finished':
            raise ValueError('only an exactly identified finished terminal can be pruned')
        return terminal

    @staticmethod
    def prune_tab(value, member):
        """The space holding the member's tab in a document_shape value, None when no tab shows the
        member, or the refusal prune_finished makes. Pure: value is not changed. tasks.py retirable
        shapes the document once and asks this for every row."""
        found=[(s,t) for s in value['spaces'] for t in s['tabs']
               if any(address==member['pane'] for _,address in leaves(t['root']))]
        if not found:
            return None
        if len(found)!=1:
            raise ValueError('ambiguous finished terminal layout')
        space,tab=found[0]
        if space['id']!=member['workspace_id'] or tab['id']!=member['tab_id']:
            raise ValueError('moved allocations are excluded from automatic retirement')
        _,address=owned_tab(tab)
        if address!=member['pane'] or len(space['tabs'])<2:
            raise ValueError('pruning must retain the recorded anchor tab')
        return space

    @staticmethod
    def prune_layout(raw, member):
        """The herdr-app document without the member's tab, or the refusal prune_finished makes. Pure."""
        value=document_shape(raw)
        space=Hc.prune_tab(value, member)
        if space is not None:
            space['tabs']=[item for item in space['tabs'] if item['id']!=member['tab_id']]
        return value

    def prune_finished(self, group, member):
        self.prune_check(member)
        def intent(raw):
            return self.prune_layout(raw, member)
        with self.connect() as connection:
            for turn in range(3):
                self.attest_connection(connection)
                current=connection.request('doc.get',{'name':'herdr-app'})
                candidate=intent(current['value'])
                if candidate==current['value']:
                    return dict(version=current['version'],already_pruned=True)
                if self.verify_terminal(member).get('state')!='finished':
                    raise ValueError('finished terminal identity changed before pruning')
                try:
                    result=connection.request('doc.set',dict(name='herdr-app',version=current['version'],value=candidate))
                    actual=connection.request('doc.get',{'name':'herdr-app'})
                    if intent(actual['value'])!=actual['value']:
                        raise ValueError('prune readback still contains the allocation')
                    return result
                except Conflict:
                    if turn==2: raise ValueError('third prune conflict')
                except TimeoutError:
                    with self.connect() as readback:
                        self.attest_connection(readback)
                        actual=readback.request('doc.get',{'name':'herdr-app'})
                    if intent(actual['value'])==actual['value']:
                        return dict(version=actual['version'],reconciled=True)
                    raise ValueError('prune publication remains ambiguous')


SHORT_TITLE_LIMIT = 30
# The controller-title part of a space name (review N4): the title is whatever the controller
# terminal's program set, so it is cut like a tab title, only longer.
SPACE_TITLE_LIMIT = 40
TASK_KIND_WORDS = ('build', 'plan', 'ops', 'research', 'review', 'helper')


def display_text(value):
    """One line of display text: control characters out, whitespace collapsed, leading glyphs dropped.

    Claude Code and Codex put a status glyph (a star or a braille spinner) in front of their
    terminal titles; a space name written once must not keep the glyph of that moment.
    """
    text = ''.join(' ' if unicodedata.category(ch)[0] == 'C' else ch for ch in str(value or ''))
    text = ' '.join(text.split())
    while text and unicodedata.category(text[0]) == 'So':
        text = text[1:].lstrip()
    return text


def worker_space_name(title, controller):
    """`Workers · <controller title>`, or `Workers · <controller address>` when the title is empty.

    The title part keeps at most SPACE_TITLE_LIMIT characters, cut at a word (short_title).
    """
    return 'Workers · ' + (short_title(display_text(title), SPACE_TITLE_LIMIT) or controller)


def space_name(group):
    """The document name of a group's space: the readable name of a new group, else the stable name."""
    return group.get('space_name') or group['name']


def short_title(text, limit=SHORT_TITLE_LIMIT):
    """At most `limit` characters of text, cut at a word; a first word longer than that is cut."""
    words, kept = text.split(), ''
    for word in words:
        candidate = (kept + ' ' + word).strip()
        if len(candidate) > limit:
            break
        kept = candidate
    if not kept and words:
        kept = words[0][:limit]
    return kept.rstrip(' ,;:-')


def worker_role(task, helper):
    if helper:
        return 'helper'
    return task.get('task_kind') if task.get('task_kind') in {'review', 'plan'} else 'build'


def helper_number(task, helper):
    """The 1-based position of a helper record among every helper of the task, attempts in order.

    Helper ordinals restart with each attempt, so the position, not the ordinal, tells the tabs of
    one task apart (review N5). A record not found in the task counts by its ordinal.
    """
    found = [h for attempt in task.get('attempts', []) for h in attempt.get('helpers', [])]
    for index, record in enumerate(found):
        if record is helper:
            return index + 1
    return helper.get('ordinal') or 1


def worker_tab_name(task, helper):
    """`<Linear ID> <short title> · <role>`: the hc tab name of a new worker or helper allocation.

    helper is the helper's ledger record, or None for a worker.

    The second and later helper tabs of one task end in ` #<n>` (helper_number).
    """
    linear = display_text((task.get('linear') or {}).get('child')) or str(task['id'])[:8]
    topic = display_text(task.get('topic'))
    prefix = re.match(r'(\w+)\s*:\s*', topic)
    if prefix and prefix.group(1).lower() in TASK_KIND_WORDS:
        topic = topic[prefix.end():]
    topic = re.sub(r'\(\s*' + re.escape(linear) + r'\s*\)|\b' + re.escape(linear) + r'\b', ' ', topic)
    title = short_title(' '.join(topic.replace('()', ' ').split()))
    name = ' '.join(part for part in (linear, title) if part) + ' · ' + worker_role(task, helper)
    number = helper_number(task, helper) if helper else 1
    return name + (' #%d' % number if number > 1 else '')


def document_visibility(document, group, member):
    """What the herdr-app document shows of one allocation: its space, its tab in that space and
    the terminal's pane in that tab. Yebisu and the official app draw only these."""
    spaces = [s for s in document.get('spaces', []) if isinstance(s, dict) and s.get('id') == group['workspace_id']]
    tabs = [t for t in (spaces[0].get('tabs', []) if spaces else [])
            if isinstance(t, dict) and t.get('id') == member.get('tab_id')]
    pane = bool(tabs) and any(address == member.get('pane') for _, address in leaves(tabs[0].get('root')))
    return dict(space=bool(spaces), tab=bool(tabs), pane=pane)


def require_visible(document, group, member):
    """Refuse unless the document holds the allocation's space, tab and pane (hc-route.md)."""
    seen = document_visibility(document, group, member)
    missing = [part for part in ('space', 'tab', 'pane') if not seen[part]]
    if missing:
        raise ValueError(
            'herdr-app document readback lacks the %s of allocation %s (space %s, tab %s, terminal %s), '
            'so Yebisu cannot show it; the terminal and its receipts stay recorded. Report: tasks.py '
            'group-reconcile --report --owner %s --hc-session %s; republish: tasks.py group-reconcile '
            '--owner %s --hc-session %s --group-key %s --generation %s --evidence <file>' % (
                ', '.join(missing), member.get('allocation_id'), group['workspace_id'], member.get('tab_id'),
                member.get('pane'), group['creator_owner'], group['target']['session'], group['creator_owner'],
                group['target']['session'], group['key'], group['generation']))
    return seen


def adapter(owner, args, proof=None):
    proof = caller_proof(owner) if proof is None else proof
    if args.hc_session:
        return Hc(owner, args.hc_session, getattr(args, 'machine', None), proof)
    return Herdr(owner, args.herdr_session, getattr(args, 'machine', None), proof)


def sanitized(recipe, task, attempt, root, hc=False, controller_path=None):
    result = copy.deepcopy(recipe)
    env_set, env_unset = result.get('env_set', {}), result.get('env_unset', [])
    if (not isinstance(env_set, dict) or not isinstance(env_unset, list)
            or any(not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', key) or not isinstance(value, str)
                   for key, value in env_set.items())
            or any(not isinstance(key, str) or not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', key)
                   for key in env_unset)):
        raise ValueError('invalid launch environment')
    result['env_set'] = {key: value for key, value in env_set.items()
                         if key not in CONTROLLER_ENV and not key.startswith('COS_')}
    result['env_unset'] = list(dict.fromkeys([*env_unset, *sorted(CONTROLLER_ENV)]))
    if hc:
        result['env_set']['PATH'] = controller_path or os.environ['PATH']
    result['env_set'].update(COS_WORKER_TASK_ID=task['id'], COS_WORKER_ATTEMPT=str(attempt['number']),
                             COS_STATE_DIR=str(Path(root).absolute()))
    work_root = (attempt.get('execution_context') or {}).get('work_root')
    if work_root:
        result['env_set']['COS_WORK_DIR'] = work_root
    result['env_set'].update(ledger_env(attempt))
    return result


LEDGER_ENV = {'creds': 'COS_LEDGER_CREDS', 'state': 'COS_LEDGER_STATE', 'config': 'COS_LEDGER_CONFIG'}


def ledger_env(attempt):
    """The worker's ledger variables (design 9.4 step 4). Only an attempt that worker-open --ledger-mode work
    opted in gets COS_LEDGER_MODE=work with the absolute paths recorded at issuance; every other attempt gets
    none, so its hooks and inbox.py stay in files mode. sanitized() has already dropped any COS_ variable a
    recipe carried."""
    ledger = attempt.get('ledger')   # written only by worker-open --ledger-mode work
    if not ledger:
        return {}
    env = {'COS_LEDGER_MODE': 'work'}
    for field, name in LEDGER_ENV.items():
        value = ledger.get(field)
        if value is None and field == 'config':
            continue
        if not isinstance(value, str) or not value.startswith('/') or '\0' in value:
            raise ValueError('ledger work mode needs an absolute %s path on the attempt' % field)
        env[name] = value
    return env


def prepared_worker_argv(plan, attempt):
    """Build a resume from the immutable plan without allocating a new session."""
    prefix = list(plan['argv'])
    if attempt.get('reuse'):
        session = attempt.get('resume_session')
        if not session or not re.fullmatch(r'[0-9a-f-]{36}', session):
            raise ValueError('resume requires its observed native UUID')
        if attempt['kind'] == 'claude' and '--session-id' in prefix:
            if prefix.count('--session-id') != 1:
                raise ValueError('Claude plan has ambiguous session options')
            position = prefix.index('--session-id')
            if position + 1 >= len(prefix) or prefix[position + 1] != session:
                raise ValueError('Claude resume does not match the bound session')
            del prefix[position:position + 2]
        prefix[1:1] = ['--resume', session] if attempt['kind'] == 'claude' else ['resume', session]
    agent = attempt.get('agent')
    if attempt.get('kind') == 'claude' and isinstance(agent, str) and agent:
        if '--name' in prefix:
            raise ValueError('Claude plan already sets --name')
        insert_at = 3 if attempt.get('reuse') else 1
        prefix[insert_at:insert_at] = ['--name', agent]
    return prefix


def verify_auto_helper_scope(root, task, args):
    """Owner decision on auto helpers (answer-3-auto-helpers.md, option A).

    An auto-v1 agent helper needs its own controller-registered quota decision bound to its
    ordinal, recipe, model, host, nonce and owner epoch, plus a managed helper-start. Neither
    exists in this build, so every auto-v1 helper ingress refuses before any native mutation;
    legacy #1304 helpers are unaffected because this is only called for auto-v1 tasks.
    """
    raise ValueError('auto_v1_helper_scope_unavailable: no helper-scoped quota decision or managed helper-start')


def verify_legacy_recipe(root, task, attempt, recipe):
    """Plan line 231 / L13: a legacy-native argv is the documented construction and nothing else.

    Claude: claude [--resume S] PROMPT --model M --effort E [approved floor suffix].
    Codex:  codex [resume S] [--no-daemon] -m M -c model_reasoning_effort=E
            [-c check_for_update_on_startup=false] PROMPT.
    Any other token (aliases, equal forms, duplicates, generic -c, permission, sandbox,
    trust, print or remote options) refuses; auto-v1 never uses this fallback.
    """
    kind, argv = attempt.get('kind'), list(recipe.get('argv') or [])
    if task.get('quota_policy') == 'auto-v1' or kind not in {'claude', 'codex'} or not argv:
        return False
    if Path(argv.pop(0)).name != kind:
        return False
    if attempt.get('reuse'):
        expected = ['--resume' if kind == 'claude' else 'resume', attempt.get('resume_session')]
        if argv[:2] != expected:
            return False
        del argv[:2]
    options = list(attempt.get('launch_options') or [])
    if kind == 'claude':
        if options and verify_floor_options(root, task, options) is not True:
            return False
        if not argv or argv[0].startswith('-'):
            return False
        constructed = [argv[0], '--model', attempt['model'], '--effort', attempt['effort'], *options]
        return argv == constructed
    if options:
        return False
    if argv[:1] == ['--no-daemon']:
        del argv[0]
    base = ['-m', attempt['model'], '-c', 'model_reasoning_effort=' + attempt['effort']]
    if argv[:4] != base:
        return False
    del argv[:4]
    if argv[:2] == ['-c', 'check_for_update_on_startup=false']:
        del argv[:2]
    return len(argv) == 1 and not argv[0].startswith('-')


def launch_recipe(root, task, attempt, args, helper=False, authorization=None, started=False):
    path = getattr(args, 'launch_file', None)
    hc = bool(args.hc_session)
    if helper and hc:
        kind,name = args.kind,args.agent_name
        if kind == 'shell':
            if path:
                raise ValueError('plain shell helpers do not take an agent launch file')
            return None
        if not path or not name:
            raise ValueError('hc agent helper requires its prepared launch file and agent name')
        path=Path(path)
        if not path.is_absolute() or not path.is_relative_to(Path(root)/task['id']):
            raise ValueError('helper launch file must be inside the task directory')
        raw=read_bytes(path)
        if authorization and authorization.delegated:
            approval=(authorization.body.get('recipes') or {}).get(str(args.ordinal))
            if (not approval or approval.get('path') != str(path)
                    or approval.get('sha256') != hashlib.sha256(raw).hexdigest()
                    or approval.get('kind') != kind or approval.get('agent_name') != name):
                raise ValueError('hc helper recipe/kind/name is not currently controller-approved')
        recipe=json.loads(raw)
        if (recipe.get('cwd') != task['cwd'] or not isinstance(recipe.get('argv'),list)
                or not recipe['argv'] or not all(isinstance(arg,str) and '\0' not in arg for arg in recipe['argv'])
                or not any(Path(arg).name == kind for arg in recipe['argv'])
                or (kind == 'codex' and '--no-daemon' not in recipe['argv'])):
            raise ValueError('invalid native hc helper launch recipe')
        controller_path=(recipe.get('env_set') or {}).get('PATH') if authorization and authorization.delegated else None
        if authorization and authorization.delegated and not controller_path:
            raise ValueError('approved hc recipe needs the controller PATH')
        return sanitized(recipe,task,attempt,root,True,controller_path)
    if path:
        path = Path(path)
        task_dir = Path(root) / task['id']
        if not path.is_absolute() or not path.is_relative_to(task_dir):
            raise ValueError('launch file must be contained in this task directory')
        recipe = json.loads(read_bytes(path))
        if (not isinstance(recipe.get('argv'), list) or not recipe['argv']
                or not all(isinstance(arg, str) and '\0' not in arg for arg in recipe['argv'])
                or recipe.get('cwd') != task['cwd']):
            raise ValueError('launch recipe has invalid argv/cwd')
        if attempt.get('kind') == 'agy':
            import agy
            if recipe.get('source') is not None or 'fallback_reason' in recipe:
                raise ValueError('agy has no legacy-native launch; only its frozen default recipe')
            # Only a journaled start may keep its creator's epoch; every dispatch needs the current one.
            epoch = started_owner_epoch(task, attempt) if started else owner_epoch(task)
            agy.verify_frozen_plan(root, task, attempt, epoch)
            plan = attempt['default_launch_plan']
            turn = attempt.get('turn_launch_request') or {}
            log = task_dir / ('agy-cli-%s.log' % attempt['number'])
            if started:
                trusted = attempt.get('trusted_worktree')
            else:
                trusted = verified_cos_worktree((attempt.get('execution_context') or {}).get('execution_cwd') or task.get('cwd'))
            expected_argv = agy.launch_argv(plan['argv'][0], attempt['model'], attempt['effort'], log,
                                            turn.get('prompt'), attempt.get('resume_session'),
                                            trusted_worktree=trusted)
            expected_env = {key: value for key, value in plan['env_set'].items() if key not in CONTROLLER_ENV}
            if hc:
                expected_env['PATH'] = os.environ['PATH']
            expected_unset = list(dict.fromkeys([*plan['env_unset'], *sorted(CONTROLLER_ENV)]))
            if (recipe['argv'] != expected_argv or recipe.get('env_set') != expected_env
                    or recipe.get('env_unset') != expected_unset):
                raise ValueError('agy launch recipe differs from frozen native-default request')
            return sanitized(recipe, task, attempt, root, hc)
        plan = attempt.get('launch_plan')
        if plan and plan.get('launch_ready'):
            prefix = prepared_worker_argv(plan, attempt)
            wanted = sanitized(plan, task, attempt, root, hc)
            actual = sanitized(recipe, task, attempt, root, hc)
            turn = attempt.get('turn_launch_request') or {}
            if (recipe['argv'][:len(prefix)] != prefix
                    or len(recipe['argv']) != len(prefix)+1+len(attempt.get('launch_options', []))
                    or not isinstance(turn.get('prompt'), str)
                    or recipe['argv'][len(prefix)] != turn['prompt']
                    or (attempt.get('launch_options') and recipe['argv'][-len(attempt['launch_options']):] != attempt['launch_options'])
                    or actual['env_set'] != wanted['env_set'] or actual['env_unset'] != wanted['env_unset']):
                raise ValueError('launch recipe differs from immutable profile/session/options')
        elif (recipe.get('source') != 'legacy-native' or not recipe.get('fallback_reason')
                or any(recipe.get(field) != attempt.get(field) for field in ('kind', 'model', 'effort', 'profile'))):
            raise ValueError('legacy native launch requires its recorded fallback and model/profile/effort')
        else:
            verifier = globals().get('verify_legacy_recipe')
            if verifier is None or verifier(root, task, attempt, recipe) is not True:
                raise ValueError('legacy native launch recipe verification is unavailable')
            argv = recipe['argv']
            executable = Path(argv[0]).name
            def flag_value(names, value):
                return any(arg in names and index+1 < len(argv) and argv[index+1] == value
                           for index, arg in enumerate(argv))
            if (executable != attempt['kind'] or not flag_value({'-m', '--model'}, attempt['model'])
                    or (attempt['kind'] == 'claude' and not flag_value({'--effort'}, attempt['effort']))
                    or (attempt['kind'] == 'codex' and not flag_value({'-c', '--config'}, 'model_reasoning_effort='+attempt['effort']))):
                raise ValueError('legacy argv must explicitly match the reserved harness/model/effort')
            if attempt.get('reuse'):
                session = attempt.get('resume_session')
                expected = ['--resume', session] if attempt['kind'] == 'claude' else ['resume', session]
                if not session or argv[1:3] != expected:
                    raise ValueError('legacy resume must preserve the recorded native session')
        if hc and attempt['kind'] == 'codex' and '--no-daemon' not in recipe['argv']:
            raise ValueError('hc Codex requires --no-daemon')
        return sanitized(recipe, task, attempt, root, hc)
    if attempt.get('kind') == 'agy':
        raise ValueError('agy worker-open requires its task-contained launch file')
    if task.get('quota_policy') == 'auto-v1':
        raise ValueError('auto-v1 allocation requires its task-contained launch file')
    if hc:
        if helper:
            return None
        raise ValueError('hc worker-open requires --launch-file')
    return sanitized(attempt.get('launch_plan') or {}, task, attempt, root)


def history_group(registry, key, generation):
    group = registry['groups'].get(key)
    if group is None:
        raise ValueError('allocation group is absent from registry')
    if group['generation'] == generation:
        return group
    old = [item for item in group.get('history', []) if item['generation'] == generation]
    if len(old) != 1:
        raise ValueError('ambiguous/missing historical generation')
    return old[0]


def allocator_labels(labels):
    """Project an hc label set onto the keys the allocator owns.

    The allocator writes herdr.space, herdr.tab and cos.* labels; a consuming
    app may add labels of its own (herdr-app 0.1.15 adds `where`), and those
    say nothing about which allocation a terminal belongs to.
    """
    return {key: value for key, value in labels.items()
            if key in {'herdr.space', 'herdr.tab'} or key.startswith('cos.')}


def validate_record(root, backend, record):
    path = Path(record.get('creation_receipt') or '/')
    if not path.is_relative_to(Path(root).absolute()):
        raise ValueError('foreign receipt path')
    if record.get('role') == 'anchor':
        expected = Path(root) / 'worker-spaces' / record['group_key'] / ('g'+str(record['generation'])) / 'anchor.json'
    else:
        expected = Path(root) / record['task_id'] / ('placement-'+str(record['attempt'])) / (record['allocation_id']+'.json')
    if path != expected:
        raise ValueError('receipt path belongs to another allocation')
    response = check_receipt(record)
    if isinstance(backend, Hc):
        facts=backend.creation_facts(response,record)
        native_labels, owned = facts.get('labels'), record.get('labels')
        # Only the allocator-owned keys must equal the creation labels: a
        # missing, changed or unexpected owned key fails, foreign keys do not.
        if (not isinstance(native_labels, dict) or not isinstance(owned, dict) or not owned
                or allocator_labels(native_labels) != owned or facts.get('notify') is not False):
            raise ValueError('creation receipt labels/notify disagree')
    identity = backend.identities(response, record)
    for field in ('workspace_id', 'tab_id', 'pane', 'terminal_id', 'created_ms'):
        if identity.get(field) != record.get(field):
            raise ValueError('creation receipt belongs to another allocation')
    return response


def ledger_task(root, task_id):
    """The task as the ledger has it now, for a check just before a step that cannot be undone: from the service where
    that is authoritative (task.json is its export and may be behind), else from task.json."""
    import tasks
    store = tasks.ledger_at(root)
    if tasks.service_authoritative(store):
        return store.read_task(task_id)
    return json.loads(read_bytes(Path(root) / task_id / 'task.json'))


def _task_records(root):
    """The bytes of each file Path(root).glob('*/task.json') yields, read with fewer system calls.

    read_bytes walks every parent of every file; here it reads the first file only, which checks
    the root and its parents once. A later file is read directly when it is a regular file, opened
    without following links, in a task directory that is not a link; anything else is left to
    read_bytes, which reads or refuses it as the full scan does. A root that cannot be listed raises
    instead of yielding nothing, which only makes a caller refuse more.
    """
    with os.scandir(root) as listing:
        entries = list(listing)
    first = True
    for entry in entries:
        try:
            if not entry.is_dir():
                continue
            plain = entry.is_dir(follow_symlinks=False)
        except OSError:
            continue
        path = os.path.join(entry.path, 'task.json')
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError:
            first = False
            yield read_bytes(path)
            continue
        try:
            info = os.fstat(fd)
            regular = stat.S_ISREG(info.st_mode) and info.st_size <= LIMIT
            data = os.read(fd, info.st_size + 1) if regular else b''
        finally:
            os.close(fd)
        if first or not plain or not regular or len(data) != info.st_size:
            data = read_bytes(path)
        first = False
        yield data


def controller_spaces(root, backend, inventory, quick=False):
    """Spaces of every controller of this route: the backend's own and every task owner's in root.

    quick (tasks.py retirable's prune check, run on every status) reads the same files through
    _task_records instead of read_bytes, and parses every one the same way, so the answer is the
    same; only a record replaced while it is read is not refused. An authoritative service is asked instead.
    """
    import tasks
    controllers = {backend.controller} if backend.controller else set()
    records = _task_records(root) if quick else (read_bytes(path) for path in Path(root).glob('*/task.json'))
    store = tasks.ledger_at(root)
    host = owner_host()
    for task in store.iter_tasks() if tasks.service_authoritative(store) else map(json.loads, records):
        owner = task.get('owner', '')
        if host is not None:   # M11: only this host's own controllers are local; another host's id is skipped
            try:
                owner = local_owner(owner, host)
            except ValueError:
                continue
        prefix, _, identity = owner.rpartition('#')
        if ((backend.target['route'] == 'hc' and prefix == 'hc:'+backend.target['session'])
                or (backend.target['route'] == 'herdr1' and prefix == backend.target['socket_or_core'])):
            controllers.add(identity)
    spaces = {item.get('workspace_id') for key, item in inventory['panes'].items() if key in controllers}
    if isinstance(backend, Hc):
        spaces.update(item.get('labels', {}).get('herdr.space') for key, item in inventory['terminals'].items()
                      if key in controllers)
    return spaces


def relocated(backend, member, item):
    """Whether native readback shows this terminal somewhere other than its receipt says.

    An hc terminal can live without a layout leaf: it was never published, or the app dropped
    the leaf. No leaf is no location, so it is not a move. A Herdr pane always has a location.
    """
    if isinstance(backend, Hc) and item.get('workspace_id') is None and item.get('tab_id') is None:
        return False
    return item.get('workspace_id') != member['workspace_id'] or item.get('tab_id') != member['tab_id']


def layout_drift(group):
    """The drift a ready hc group records when only its space left the herdr-app document (review N1).

    group-reconcile republishes such a group instead of asking for the displaced-generation
    reconciliation, which needs every member's attempt to be settled first.
    """
    return dict(reason='layout-absent', workspace_id=group['workspace_id'])


def republish_command(group):
    return ('tasks.py group-reconcile --owner %s --hc-session %s --group-key %s --generation %s --evidence <file>'
            % (group['creator_owner'], group['target']['session'], group['key'], group['generation']))


def reconcile_group(root, registry, group, backend, inventory):
    if (group.get('key') != group_key(group['creator_owner'], group['target'])
            or group['target'] != backend.target):
        raise ValueError('group full-key/target identity differs')
    validate_record(root, backend, group['anchor'])
    check_receipt(group)
    if group['workspace_id'] != group['anchor']['workspace_id']:
        raise ValueError('group workspace differs from anchor receipt')
    if group['workspace_id'] in controller_spaces(root, backend, inventory):
        raise ValueError('controller space is forbidden')
    if group['state'] in {'creating', 'ambiguous'}:
        raise ValueError('unresolved creation/publication intent; reconcile before allocation')
    try:
        anchor = backend.locate(group['anchor'], inventory)
    except ValueError as error:
        group['state']='displaced';group['drift']=dict(allocation_id='anchor',reason=str(error))
        save_registry(root,registry)
        raise
    if group['workspace_id'] not in inventory['spaces']:
        live = [backend.locate(m, inventory) for m in [group['anchor'], *group['members']] if m.get('pane')]
        was_ready = group['state'] == 'ready'
        group['state'] = 'displaced' if any(live) else 'missing'
        if group['state'] == 'displaced' and was_ready and isinstance(backend, Hc):
            # Only the layout is gone: the live terminals never moved, so group-reconcile may
            # put the space back (layout_drift). Any other displacement keeps its own record.
            group['drift'] = layout_drift(group)
        elif group['state'] == 'missing' and group.get('drift') == layout_drift(group):
            group.pop('drift')
        save_registry(root, registry)
        if group['state'] == 'displaced':
            if group.get('drift') == layout_drift(group) and not group.get('reconciliation'):
                raise ValueError('group layout is absent but native members are live; republish it: '
                                 + republish_command(group))
            raise ValueError('group layout is absent but native members are live')
        return 'missing'
    if anchor is None:
        group['state'] = 'displaced'
        save_registry(root, registry)
        raise ValueError('anchor is missing or replaced')
    if isinstance(backend, Hc):
        known = {m.get('pane'): m for m in [group['anchor'], *group['members']] if m.get('pane')}
        own_tabs = {m.get('tab_id'): m for m in known.values()}
        for tab in inventory['spaces'][group['workspace_id']]['tabs']:
            if empty_tab(tab) and tab['id'] in own_tabs:
                owner = own_tabs[tab['id']]
                if (inventory['terminals'].get(owner['pane']) or {}).get('state') == 'live':
                    raise ValueError('own tab %s lost the pane of its live terminal %s; republish it: %s'
                                     % (tab['id'], owner['pane'], republish_command(group)))
                raise ValueError('own tab %s lost its pane and terminal %s is not live; remove the empty '
                                 'tab in the app, then run worker-open again' % (tab['id'], owner['pane']))
            _, address = owned_tab(tab)
            if address not in known or known[address]['tab_id'] != tab['id']:
                raise ValueError('foreign/unreceipted tab in owned space')
    try:
        backend.anchor_ok(group['anchor'], anchor)
    except ValueError:
        group['state'] = 'displaced'
        save_registry(root, registry)
        raise
    for member in group['members']:
        if not member.get('pane'):
            if member.get('state') != 'reserved':
                raise ValueError('ambiguous member creation intent')
            continue
        validate_record(root, backend, member)
        try:
            item = backend.locate(member, inventory)
        except ValueError as error:
            group['state']='displaced'
            group['drift']=dict(allocation_id=member['allocation_id'],pane=None,reason=str(error))
            save_registry(root,registry)
            raise
        if item is not None and (relocated(backend, member, item)
                or item.get('pane_id') != member.get('native_pane', member['pane'])):
            group['state'] = 'displaced'
            group['drift'] = dict(allocation_id=member['allocation_id'], pane=item['pane_id'],
                                  workspace_id=item.get('workspace_id'), tab_id=item.get('tab_id'))
            save_registry(root, registry)
            raise ValueError('live member was moved; preserve original binding')
    if group['state'] == 'displaced':
        if layout_displaced(group):
            raise ValueError('group was displaced only by its absent layout; republish it: ' + republish_command(group))
        raise ValueError('displaced group needs explicit reconciliation')
    return 'ready'


def creation_path(root, member):
    if member['role'] == 'anchor':
        return Path(root) / 'worker-spaces' / member['group_key'] / ('g'+str(member['generation'])) / 'anchor.json'
    return Path(root) / member['task_id'] / ('placement-'+str(member['attempt'])) / (member['allocation_id']+'.json')


def created_identity(backend,response,member):
    identity=(backend.capture_identity(response,member) if isinstance(backend,Hc) else backend.identities(response,member))
    if member['role']!='anchor' and identity['workspace_id']!=member['workspace_id']:
        raise ValueError('native creation returned a different workspace; preserve receipt and stop')
    return identity


def recover_creation(root, backend, member):
    """Only a saved native response can resolve a lost registry/ledger save."""
    path = creation_path(root, member)
    if not path.exists():
        raise ValueError('ambiguous native creation without a saved response; never create again')
    raw = read_bytes(path)
    response = json.loads(raw)
    member.update(creation_receipt=str(path), creation_sha256=hashlib.sha256(raw).hexdigest())
    member.update(created_identity(backend,response,member))
    validate_record(root, backend, member)


def recorded_publication_state(group, member):
    saved=[m.get('publication_state') for m in group['members'] if m['allocation_id']==member['allocation_id']]
    if len(saved)!=1:
        raise ValueError('no unique registered publication state')
    return saved[0]


def publish_created(root, registry, group, member, backend):
    if isinstance(backend,Hc):
        member['publication_state']='started'
        save_registry(root,registry)
    result=backend.publish(group,member)
    if isinstance(backend,Hc):
        member['publication_state']='done'
        save_registry(root,registry)
    return result


def reconcile_publication(root, registry, group, member, backend, inventory):
    actual=inventory['document']
    if backend.intent(actual,group,member)!=actual:
        if member.get('publication_state')!='not-started':
            raise ValueError('publication remains ambiguous; never repeat a possible document mutation')
        if group['workspace_id'] in controller_spaces(root,backend,inventory):
            raise ValueError('controller space is forbidden')
        member['publication_receipt']=publish_created(root,registry,group,member,backend)
        inventory=backend.inventory()
        if backend.intent(inventory['document'],group,member)!=inventory['document']:
            raise ValueError('publication native readback differs')
    return inventory


def recover_group(root, registry, group, backend):
    if group['state'] not in {'creating', 'ambiguous'}:
        return
    if group['target'] != backend.target or group['key'] != group_key(group['creator_owner'], group['target']):
        raise ValueError('ambiguous group target differs')
    if discard_empty_intent(root, registry, group, backend):
        return False
    anchor = group['anchor']
    recover_creation(root, backend, anchor)
    group.update(workspace_id=anchor['workspace_id'], creation_receipt=anchor['creation_receipt'],
                 creation_sha256=anchor['creation_sha256'])
    current = backend.inventory()
    if isinstance(backend, Hc):
        current=reconcile_publication(root,registry,group,anchor,backend,current)
    if group['workspace_id'] in controller_spaces(root, backend, current):
        raise ValueError('controller space is forbidden')
    item = backend.locate(anchor, current)
    if item is None:
        raise ValueError('saved anchor response has no live native identity')
    backend.anchor_ok(anchor, item)
    group['state'] = 'ready'
    save_registry(root, registry)


def inventory_fingerprint(inventory, group=None):
    if group is not None and group.get('pre_create_inventory_scope') == 'intent-v1':
        historical={old.get('workspace_id') for old in group.get('history',[])}
        spaces={wid:space for wid,space in inventory['spaces'].items()
                if wid == group.get('workspace_id') or (wid not in historical and
                    any(space['native'].get(key) == group['name'] for key in ('label','name')))}
        anchor=group['anchor']
        terminals={address:item for address,item in inventory.get('terminals',{}).items()
                   if address == anchor.get('pane') or item.get('name') == anchor['agent_name']
                   or (group.get('workspace_id') is not None and
                       item.get('labels',{}).get('herdr.space') == group['workspace_id'])}
        inventory=dict(spaces=spaces,terminals=terminals)
    identities={address:{key:item.get(key) for key in ('address','created_ms','pid','argv','cwd','state','labels','parent','notify','die_with_parent')}
                for address,item in inventory.get('terminals',{}).items()}
    topology={wid:dict(tabs=space['tabs'],panes=[{key:item.get(key) for key in ('workspace_id','tab_id','pane_id','terminal_id')}
                                              for item in space['panes']]) for wid,space in inventory['spaces'].items()}
    return hashlib.sha256(compact(dict(terminals=identities,spaces=topology)).encode()).hexdigest()


def discard_empty_intent(root, registry, group, backend):
    """Retain a rejected intent only when complete inventory proves no native change."""
    if not group.get('creation_rejected'):
        return False
    path=creation_path(root,group['anchor'])
    if path.exists() or path.is_symlink():
        return False
    before=group.get('pre_create_inventory_sha256')
    current=inventory_fingerprint(backend.inventory(),group)
    if not before or (before != current and not group.get('pre_dispatch_refused')):
        return False
    retire_intent(root,registry,group,path,verified_inventory_sha256=current)
    return True


def retire_intent(root, registry, group, path, **audit):
    """Keep an audit copy of a never-created generation, then restore the previous one."""
    rejected=copy.deepcopy(group);rejected['state']='rejected';rejected.update(audit)
    record=path.parent/('rejected-'+secrets.token_hex(16)+'.json')
    write_json(record,rejected,exclusive=True)
    history=group.get('history',[])
    if history:
        previous=copy.deepcopy(history[-1]);previous['history']=copy.deepcopy(history[:-1])
        registry['groups'][group['key']]=previous
    else:
        del registry['groups'][group['key']]
    save_registry(root,registry)
    return record


def intent_objects(inventory, group):
    """Native objects an unanswered creation of this generation could have made."""
    historical={old.get('workspace_id') for old in group.get('history',[])}
    anchor,space_id=group['anchor'],group.get('workspace_id')
    found=set()
    for wid,space in inventory['spaces'].items():
        if wid not in historical and ((space_id is not None and wid==space_id)
                or any(space['native'].get(key)==group['name'] for key in ('label','name'))):
            found.add('space:'+str(wid))
    for address,item in [*inventory.get('terminals',{}).items(),*inventory['panes'].items()]:
        labels=item.get('labels') or {}
        if (item.get('name')==anchor['agent_name']
                or (space_id is not None and labels.get('herdr.space')==space_id)):
            found.add('terminal:'+str(address))
    return sorted(found)


def settle_ambiguous_group(root, args, clock=time.time):
    """Controller-confirmed exit from an ambiguous creation that left nothing behind.

    An unclassified native failure (plain-text stderr, timeout, lost response)
    cannot tell a refusal from a lost answer, so allocation never settles it on
    its own. The verified creator settles it here once it has waited out a late
    creation and checked the native side itself: the call still refuses while any
    creation receipt exists or complete native readback shows any object the
    intent could have made, so a group that really was created is never dropped.
    """
    backend=adapter(args.owner,args)
    registry=read_registry(root)
    group=registry['groups'].get(args.group_key)
    if not group or group['creator_owner']!=args.owner or args.group_key!=group['key'] or group['key']!=group_key(args.owner,backend.target):
        raise ValueError('only the verified creator/controller can settle this group')
    if group['target']!=backend.target or group['generation']!=args.generation or group['state']!='ambiguous':
        raise ValueError('settlement requires this exact ambiguous target/generation')
    anchor=group['anchor']
    path=creation_path(root,anchor)
    if (any(item.exists() or item.is_symlink() for item in (path,path.with_suffix('.native.json')))
            or any(anchor.get(key) for key in ('creation_receipt','native_receipt','pane','terminal_id'))
            or group.get('creation_receipt') or anchor.get('publication_state') not in (None,'not-started')):
        raise ValueError('creation receipt exists; recover the created group, never discard it')
    ambiguous_at=group.get('ambiguous_at')
    if isinstance(ambiguous_at,(int,float)) and clock()-ambiguous_at<SETTLE_QUIET_SECONDS:
        raise ValueError('a late native creation may still land; wait before settling')
    evidence=Path(args.evidence)
    if not evidence.is_absolute() or not evidence.is_relative_to(Path(root)):
        raise ValueError('settlement evidence must be a contained absolute regular artifact')
    digest=hashlib.sha256(read_bytes(evidence)).hexdigest()
    found=intent_objects(backend.inventory(),group)
    if found:
        raise ValueError('native readback shows this creation intent; never discard a created group: '+', '.join(found))
    record=retire_intent(root,registry,group,path,settlement=dict(
        purpose='ambiguous-creation-settlement',owner=args.owner,target=backend.target,
        settled_at=datetime.now(timezone.utc).isoformat(),evidence=dict(path=str(evidence),sha256=digest),
        native_readback='no intent space or terminal'))
    restored=registry['groups'].get(args.group_key)
    return dict(settled=True,group_key=args.group_key,generation=args.generation,
                rejected=dict(path=str(record),sha256=hashlib.sha256(read_bytes(record)).hexdigest()),
                restored_generation=restored['generation'] if restored else None)


def release_unstarted_member(member):
    """Return a member that never reached a native call to its pre-group 'reserved' form."""
    for field in ('workspace_id', 'tab_id', 'doc_pane', 'labels', 'expected_parent', 'expected_argv',
                  'publication_state', 'creating_at'):
        member.pop(field, None)
    member.update(state='reserved', generation=None)


def allocation_objects(backend, inventory, group, member):
    """Native objects an unanswered creation of this member could have made."""
    labels = ({'herdr.tab': member['tab_id'], 'herdr.pane': member['doc_pane'],
               'cos.allocation': member['allocation_id']} if isinstance(backend, Hc) else {})
    found = sorted(str(address) for address, item in [*inventory.get('terminals', {}).items(), *inventory['panes'].items()]
                   if item.get('name') == member['agent_name']
                   or any((item.get('labels') or {}).get(key) == value for key, value in labels.items()))
    if isinstance(backend, Hc):
        return found + [tab['id'] for space in inventory['document']['spaces'] for tab in space['tabs']
                        if tab['id'] == member['tab_id']]
    # A Herdr tab carries no allocation ID. Its label can be changed and the tab can be moved, so a tab of
    # the worker space that no receipt names counts as this creation too.
    receipted = {record.get('tab_id') for record in [group['anchor'], *group['members']]}
    return found + sorted(tab['tab_id'] for wid, space in inventory['spaces'].items() for tab in space['tabs']
                          if tab.get('label') == member['label']
                          or (wid == group['workspace_id'] and tab['tab_id'] not in receipted))


def settle_creating_member(root, args, clock=time.time):
    """Controller-confirmed exit for a member left 'creating' by an open that never finished.

    For an auto-v1 hc worker `hc run` follows the saved start intent, so a member with a lineage
    allocation intent, no saved start intent, receipt or native object was never created, even
    when the intent file and journal entry were written (unsaved_start_intent_only), or when a
    release already voided the intent the records name (released_intent_receipts). A herdr1 worker
    and a helper have no start intent, so a lost answer looks like a call that was never made: they
    also wait out a late creation, and the readback decides. Any other member, and any sign of a
    creation, is refused and left unchanged.
    """
    import tasks
    backend = adapter(args.owner, args)
    registry = read_registry(root)
    group = registry['groups'].get(args.group_key)
    if not group or group['creator_owner'] != args.owner or args.group_key != group['key'] \
            or group['key'] != group_key(args.owner, backend.target):
        raise ValueError('only the verified creator/controller can settle this group')
    if group['target'] != backend.target or group['generation'] != args.generation or group['state'] != 'ready':
        raise ValueError('member settlement requires this exact ready target/generation')
    matches = [m for m in group['members'] if m['allocation_id'] == args.allocation_id]
    if len(matches) != 1 or matches[0].get('state') != 'creating':
        raise ValueError('settlement requires one creating member with this allocation')
    member = matches[0]
    task = tasks.read_task(root, member['task_id'])
    attempts = [a for a in task.get('attempts', []) if a.get('number') == member['attempt']]
    worker = member.get('role') == 'worker'
    holders = [record for a in attempts for record in ([a] if worker else a.get('helpers', []))
               if (record.get('placement') or {}).get('allocation_id') == member['allocation_id']]
    hc_worker = worker and isinstance(backend, Hc)
    journaled = hc_worker or (worker and task.get('quota_policy') == 'auto-v1')
    refusal = 'only an auto-v1 hc worker, a herdr1 worker or a helper allocation can be settled'
    if (len(attempts) != 1 or len(holders) != 1 or member.get('role') not in {'worker', 'helper'}
            or (journaled and not member.get('launch_binding'))):
        raise ValueError(refusal)
    attempt, holder = attempts[0], holders[0]
    saved = holder['placement']
    index = (tasks.read_lineage_index(root, task['origin']) if isinstance(task.get('origin'), dict)
             else {'entries': [], 'heads': []})
    entries = index['entries']
    if journaled and len([e for e in entries if e.get('kind') == 'allocation_intent'
            and e.get('allocation_id') == member['allocation_id'] and e.get('task_id') == task['id']]) != 1:
        raise ValueError(refusal)
    directory_path = Path(root) / task['id'] / ('placement-' + str(attempt['number']))
    files = [directory_path / (member['allocation_id'] + suffix) for suffix in _RESERVED_ABSENT_SUFFIXES if suffix != '.intent.json']
    # The fields written before the native create; every other one is evidence that the creation went further.
    planned = {'workspace_id', 'tab_id', 'doc_pane', 'labels', 'publication_state'}
    released = released_intent_receipts(entries, task, attempt, member['allocation_id'])
    # An attempt's start fields describe its worker, never a helper of that worker.
    started = attempt if worker else {}
    native_start = started.get('native_start')
    recorded = [record['hc_start_intent'].get('sha256') for record in (member, saved)
                if record.get('hc_start_intent') is not None]
    if all(sha in released for sha in recorded):
        planned.add('hc_start_intent')
    if (any(item.exists() or item.is_symlink() for item in files)
            or any(record.get(field) is not None for record in (member, saved)
                   for field in _RESERVED_ABSENT_MEMBER_FIELDS if field not in planned)
            or any(record.get('publication_state') not in (None, 'not-started') for record in (member, saved))
            or (native_start is not None and (native_start.get('state') != 'intent'
                or native_start.get('intent_receipt_sha256') not in released))
            or started.get('native_started') or started.get('start_unknown')
            or any(holder.get(field) for field in _RESERVED_ABSENT_RECORD_FIELDS)
            or not unsaved_start_intent_only(root, task, attempt, member, index)):
        raise ValueError('a native creation may have happened; never discard it')
    creating_at = member.get('creating_at')
    if (not hc_worker and isinstance(creating_at, (int, float))
            and clock() - creating_at < SETTLE_QUIET_SECONDS):
        raise ValueError('a late native creation may still land; wait before settling')
    evidence = Path(args.evidence)
    if not evidence.is_absolute() or not evidence.is_relative_to(Path(root)):
        raise ValueError('settlement evidence must be a contained absolute regular artifact')
    digest = hashlib.sha256(read_bytes(evidence)).hexdigest()
    found = allocation_objects(backend, backend.inventory(), group, member)
    if found:
        raise ValueError('native readback shows this allocation; never discard it: ' + ', '.join(found))
    record = directory_path / ('rejected-' + secrets.token_hex(16) + '.json')
    write_json(record, dict(member=member, settlement=dict(
        purpose='creating-member-settlement', owner=args.owner, target=backend.target,
        settled_at=datetime.now(timezone.utc).isoformat(), evidence=dict(path=str(evidence), sha256=digest),
        native_readback='no allocation terminal or tab')), exclusive=True)
    # `saved` is the record that persists; the registry member is removed below.
    if worker:
        void_start_intent(root, task, attempt, saved, 'unsaved_start_intent')
    group['members'].remove(member)
    release_unstarted_member(saved)
    tasks.save_task(root, task)
    save_registry(root, registry)
    return dict(settled=True, group_key=args.group_key, allocation_id=args.allocation_id, task_id=task['id'],
                rejected=dict(path=str(record), sha256=hashlib.sha256(read_bytes(record)).hexdigest()))


def new_group(root, registry, key, task, backend, previous=None):
    generation = previous['generation']+1 if previous else 1
    group = dict(key=key, creator_owner=task['owner'], supervisor_owner=task['owner'],
        target=backend.target, generation=generation, state='creating', name='cos-workers-'+key[:12],
        cwd=getattr(backend,'anchor_cwd',None) or getattr(backend,'controller_cwd',None) or backend.proof.get('cwd') or os.getcwd(), workspace_id=None, members=[],
        history=previous.get('history', []) + [{k:v for k,v in previous.items() if k != 'history'}] if previous else [])
    anchor = dict(role='anchor', allocation_id='anchor', creator_owner=task['owner'], target=backend.target,
                  group_key=key, generation=generation, label='Workers', kind='shell',
                  agent_name='cos-anchor-'+secrets.token_hex(8), cwd=group['cwd'])
    group['anchor'] = anchor
    if isinstance(backend, Hc):
        group['workspace_id'] = 'cos-workers-'+key+'-g'+str(generation)
        anchor.update(workspace_id=group['workspace_id'], tab_id='cos-anchor-'+secrets.token_hex(16),
                      doc_pane='cos-pane-'+secrets.token_hex(16))
        anchor['labels'] = backend.labels(group, anchor)
        anchor['expected_parent'] = backend.controller
        anchor['publication_state']='not-started'
        group['space_name'] = worker_space_name(backend.controller_title(), backend.controller)
    inventory = backend.inventory()
    if isinstance(backend, Hc) and any(terminal['labels'].get('herdr.space') == group['workspace_id']
                                      for terminal in inventory['terminals'].values()):
        raise ValueError('foreign native space label collision; never adopt')
    historical_ids=set()
    if previous:
        for old in [*previous.get('history',[]),previous]:
            if old['target']!=backend.target or old['creator_owner']!=task['owner']:
                raise ValueError('historical generation belongs to a different owner/target')
            validate_record(root,backend,old['anchor'])
            check_receipt(old)
            historical_ids.add(old['workspace_id'])
    for space in inventory['spaces'].values():
        existing = space['native']
        existing_id=existing.get('workspace_id',existing.get('id'))
        if existing_id not in historical_ids and (existing.get('label') == group['name'] or existing.get('name') == group['name']
                or (group['workspace_id'] and existing.get('id') == group['workspace_id'])):
            raise ValueError('foreign display label/space ID collision; never adopt')
    group['pre_create_inventory_scope']='intent-v1'
    group['pre_create_inventory_sha256']=inventory_fingerprint(inventory,group)
    registry['groups'][key] = group
    save_registry(root, registry)
    path = Path(root) / 'worker-spaces' / key / ('g'+str(generation)) / 'anchor.json'
    try:
        response = backend.create_group(group, group['cwd'])
        anchor['creation_receipt'], anchor['creation_sha256'] = receipt(path, response)
        anchor.update(created_identity(backend,response,anchor))
        group.update(workspace_id=anchor['workspace_id'], creation_receipt=anchor['creation_receipt'],
                     creation_sha256=anchor['creation_sha256'])
        save_registry(root, registry)
        if isinstance(backend, Hc):
            backend.verify_terminal(anchor)
            anchor['publication_receipt'] = publish_created(root,registry,group,anchor,backend)
        current = backend.inventory()
        if group['workspace_id'] in controller_spaces(root, backend, current):
            raise ValueError('controller space is forbidden')
        item = backend.locate(anchor, current)
        if item is None:
            raise ValueError('new anchor did not survive native readback')
        backend.anchor_ok(anchor, item)
        group['state'] = 'ready'
        save_registry(root, registry)
        return group
    except (ValueError, OSError, KeyError, TypeError, subprocess.SubprocessError) as error:
        group['state'] = 'ambiguous'
        group['ambiguous_at']=time.time()
        group['creation_rejected']=isinstance(error,NativeRejected)
        group['pre_dispatch_refused']=isinstance(error,NativeRejected) and error.pre_dispatch
        save_registry(root, registry)
        try:
            discard_empty_intent(root,registry,group,backend)
        except (ValueError,OSError,KeyError,TypeError,subprocess.SubprocessError):
            pass
        raise


def record_controller_authority(root,task,member,backend):
    if backend.target['machine_id']:
        return
    attempt=task['attempts'][-1]
    controller=controller_identity(backend.target,task['owner'])
    body=dict(version=1,purpose='worker-allocation',task_id=task['id'],attempt=attempt['number'],
        nonce=attempt['nonce'],issuer_owner=task['owner'],owner_epoch=owner_epoch(task),
        group_key=member['group_key'],target=backend.target,controller=controller,
        issuer_method=backend.proof.get('method'),scope=task.get('scope'))
    path=Path(root)/task['id']/('placement-'+str(attempt['number']))/(member['allocation_id']+'-authority.json')
    if path.exists():
        reference=member.get('controller_authority')
        previous=read_reference(root,reference,path)
        if any(previous.get(key)!=body.get(key) for key in
                ('task_id','attempt','nonce','issuer_owner','owner_epoch','group_key','target')):
            raise ValueError('worker allocation authority changed')
        same_controller(previous['controller'],controller)
        return
    write_json(path,body,exclusive=True)
    member['controller_authority']=dict(path=str(path),sha256=hashlib.sha256(read_bytes(path)).hexdigest())


def attest_unused_shell(process_info):
    """Bind an unused local shell to one live PID and Linux start identity."""
    procid.require_linux('the herdr1 managed start proof')
    if not isinstance(process_info, dict):
        raise ValueError('shell process info is unavailable')
    pid, foreground = process_info.get('shell_pid'), process_info.get('foreground_processes')
    if (type(pid) is not int or pid <= 0 or not isinstance(foreground, list) or len(foreground) != 1
            or not isinstance(foreground[0], dict) or foreground[0].get('pid') != pid):
        raise ValueError('unused shell must be the sole foreground process')
    argv = foreground[0].get('argv')
    if (not isinstance(argv, list) or not argv or not isinstance(argv[0], str)
            or Path(argv[0]).name.lstrip('-') not in {'sh', 'bash', 'zsh', 'fish', 'nu', 'dash'}):
        raise ValueError('unused foreground is not a recognized shell')
    proc = Path('/proc') / str(pid)
    before = (proc / 'stat').read_text().rsplit(') ', 1)
    if len(before) != 2 or len(before[1].split()) <= 19 or proc.stat().st_uid != os.getuid():
        raise ValueError('unused shell start identity is unavailable')
    executable = os.readlink(proc / 'exe')
    shell = shutil.which(argv[0].lstrip('-')) if not os.path.isabs(argv[0]) else argv[0]
    if (executable.endswith(' (deleted)') or not shell
            or str(Path(shell).resolve(strict=True)) != executable):
        raise ValueError('unused shell executable differs from foreground')
    after = (proc / 'stat').read_text().rsplit(') ', 1)
    started = before[1].split()[19]
    if len(after) != 2 or len(after[1].split()) <= 19 or after[1].split()[19] != started:
        raise ValueError('unused shell PID changed during verification')
    return {'pid': pid, 'start_identity': started, 'executable': executable,
            'argv_sha256': hashlib.sha256(compact(argv).encode()).hexdigest()}


def capture_unused_shell(backend, member):
    """Re-read the allocated pane around the OS proof before persisting it."""
    pane = member.get('native_pane')
    if not pane or not member.get('terminal_id'):
        raise ValueError('unused shell requires a receipted native allocation')
    def current():
        return backend.call('pane', 'process-info', '--pane', pane)['result']['process_info']
    first = current()
    proof = attest_unused_shell(first)
    if current() != first:
        raise ValueError('allocated shell changed during process verification')
    return {**proof, 'pane': pane, 'terminal_id': member['terminal_id'],
            'allocation_id': member['allocation_id']}


def _safe_mise_dir(path):
    """Require a user-owned, non-world-writable directory (private primary group allowed)."""
    stat_info = os.lstat(path)
    owner_uid, owner_gid = os.getuid(), os.getgid()
    owner_name = pwd.getpwuid(owner_uid).pw_name
    own_group = False
    if stat_info.st_gid == owner_gid:
        try:
            entry = grp.getgrgid(stat_info.st_gid)
        except KeyError:
            entry = None
        own_group = bool(entry and entry.gr_name == owner_name and not entry.gr_mem)
    if (not stat.S_ISDIR(stat_info.st_mode) or stat_info.st_uid != owner_uid
            or stat_info.st_mode & 0o002 or (stat_info.st_mode & 0o020 and not own_group)):
        raise ValueError(f'unsafe mise directory {path} mode {stat.S_IMODE(stat_info.st_mode):04o}')


def resolve_mise_shim(candidate, *, owner_home=None, search_path=None, cwd=None, deadline=None):
    """Resolve a verified user-owned mise symlink shim to its canonical target inside mise installs."""
    if deadline is not None and time.monotonic() >= deadline:
        raise ValueError('mise shim verification deadline exceeded')
    home = Path.home() if owner_home is None else Path(owner_home)
    shims_dir = home / '.local/share/mise/shims'
    installs_dir = home / '.local/share/mise/installs'
    mise = home / '.local/bin/mise'
    candidate = Path(candidate)
    try:
        if '..' in candidate.parts or shims_dir.parent.is_symlink():
            return None
        shim_info = os.lstat(candidate)
        if not stat.S_ISLNK(shim_info.st_mode) or shim_info.st_uid != os.getuid():
            return None
        _safe_mise_dir(shims_dir)
        if candidate.parent.is_symlink() or candidate.parent.resolve(strict=True) != shims_dir.resolve(strict=True):
            return None
        if not mise.is_file() or mise.is_symlink():
            return None
        validate_install_tree(mise.parent, mise)
        if candidate.resolve(strict=True) != mise.resolve(strict=True):
            return None
    except (OSError, ValueError):
        return None
    tool = candidate.name
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._+-]*', tool):
        return None
    if cwd is not None and not Path(cwd).is_dir():
        return None
    env = dict(os.environ, HOME=str(home))
    if search_path is not None:
        env['PATH'] = search_path
    timeout = 10 if deadline is None else min(10, deadline - time.monotonic())
    if timeout <= 0:
        raise ValueError('mise shim verification deadline exceeded')
    try:
        installs = installs_dir.resolve(strict=True)
        run_cwd = str(cwd) if cwd is not None else None
        result = subprocess.run([str(mise), 'which', '--', tool], env=env, cwd=run_cwd, check=True,
                                capture_output=True, text=True, timeout=timeout)
        lines = result.stdout.splitlines()
        if len(lines) != 1 or not lines[0] or len(lines[0]) > 4096:
            return None
        raw_target = Path(lines[0])
        if (not raw_target.is_absolute() or '..' in raw_target.parts
                or not (raw_target.is_relative_to(installs) or raw_target.is_relative_to(installs_dir))):
            return None
        target = raw_target.resolve(strict=True)
        if not target.is_relative_to(installs) or not target.is_file():
            return None
        return str(validate_install_tree(installs, target))
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def resolve_program_path(program, *, search_path=None, cwd=None):
    """Resolve a recipe or foreground program to its canonical executable or launcher path."""
    if not isinstance(program, str) or not program:
        return None
    located = shutil.which(program, path=search_path) if not os.path.isabs(program) else program
    if not located:
        return None
    candidate = Path(located)
    try:
        resolved = candidate.resolve(strict=True)
    except OSError:
        return None
    home = Path.home()
    mise = home / '.local/bin/mise'
    try:
        shim_info = os.lstat(candidate)
        is_mise_shim = (stat.S_ISLNK(shim_info.st_mode)
                        and mise.exists() and not mise.is_symlink()
                        and resolved == mise.resolve(strict=True))
    except OSError:
        is_mise_shim = False
    if is_mise_shim:
        return resolve_mise_shim(candidate, owner_home=home, search_path=search_path, cwd=cwd)
    return str(resolved)


def attest_live_process(executable, expected_stat, expected_argv, foreground, *, launcher=None, search_path=None,
                        cwd=None, frozen_start=False):
    """Bracket Linux PID/inode/stat proof with exact native foreground reads.

    `frozen_start` is for a process whose start the ledger already bound to this executable (a
    start receipt, or a start intent that recovery checks). When the foreground program is the
    recipe's own program name, that name need not still resolve to the same file, because a native
    installer may re-point it after the start (2026-12-08: claude 2.1.337 -> 2.1.339 under live
    workers). The process itself must still run the frozen executable, which the PID/inode/stat
    proof below checks. Any other foreground program keeps the exact resolution checks.
    """
    import quota
    if (not isinstance(expected_argv, list) or not expected_argv
            or not all(isinstance(item, str) for item in expected_argv)):
        raise ValueError('native expected argv is invalid')
    first = foreground()
    if (not isinstance(first, dict) or type(first.get('pid')) is not int or first['pid'] <= 0
            or not isinstance(first.get('argv'), list) or not first['argv']
            or not all(isinstance(item, str) for item in first['argv'])
            or first['argv'][1:] != expected_argv[1:]):
        raise ValueError('native foreground argv differs from the frozen recipe')
    program = first['argv'][0]
    if not (frozen_start and program == expected_argv[0]):
        resolved_path = resolve_program_path(program, search_path=search_path, cwd=cwd)
        expected_program = expected_argv[0]
        expected_path = resolve_program_path(expected_program, search_path=search_path, cwd=cwd)
        allowed_expected = {str(executable)}
        if launcher is not None and expected_program == 'codex':
            allowed_expected.add(str(launcher))
        if (not resolved_path or not expected_path
                or resolved_path != str(executable)
                or expected_path not in allowed_expected):
            raise ValueError('native foreground executable differs from the frozen recipe')
    proof = quota.verify_native_process(first['pid'], executable, expected_stat)
    if procid.darwin():
        group, session = procid.process_group_identity(first['pid'], proof['start_identity'])
        proof.update(process_group=group, session=session)
    else:
        stat_data = (Path('/proc') / str(first['pid']) / 'stat').read_text().rsplit(') ', 1)
        if len(stat_data) != 2 or len(stat_data[1].split()) <= 19:
            raise ValueError('native process group identity is unavailable')
        fields = stat_data[1].split()
        if fields[19] != proof['start_identity'] or not fields[2].isdigit() or not fields[3].isdigit():
            raise ValueError('native process group or start identity changed')
        proof.update(process_group=int(fields[2]), session=int(fields[3]))
    if foreground() != first:
        raise ValueError('native foreground changed during process verification')
    return {**proof, 'argv_sha256': hashlib.sha256(compact(first['argv']).encode()).hexdigest()}


HC_FOREGROUND_WAIT_SECONDS = 5.0
HC_FOREGROUND_POLL_SECONDS = 0.1


def hc_worker_foreground(backend, member, *, wait=HC_FOREGROUND_WAIT_SECONDS, poll=HC_FOREGROUND_POLL_SECONDS):
    """Read the exact registered hc terminal and its current foreground.

    A terminal that hc has only just created reports no foreground until its program has started
    (about 0.4 s on macOS), so an empty foreground is read again until `wait` seconds have passed.
    """
    deadline = time.monotonic() + wait
    while True:
        item = backend.verify_terminal(member)
        if item.get('state') != 'live':
            raise ValueError('hc worker is not live')
        foreground = item.get('foreground') or {}
        if foreground.get('argv') or time.monotonic() >= deadline:
            return {'pid': foreground.get('pid'), 'argv': foreground.get('argv')}
        time.sleep(poll)


def start_holder():
    """The process that runs a native start, so that a later command can tell whether it still does."""
    return {'host': socket.gethostname(), 'pid': os.getpid(), 'start_identity': procid.start_identity(os.getpid())}


def hc_intent_record(root, task, attempt, member, token, ticks, at):
    """Persist the allocation-linked intent before hc starts any process."""
    import tasks
    entries = tasks.read_lineage_index(root, task['origin'])['entries']
    allocations = [entry for entry in entries if entry.get('kind') == 'allocation_intent'
                   and entry.get('task_id') == task['id'] and entry.get('attempt') == attempt['number']
                   and entry.get('nonce') == attempt['nonce'] and entry.get('allocation_id') == member['allocation_id']]
    if len(allocations) != 1:
        raise ValueError('hc start needs exactly one prior allocation intent')
    allocation_sha = hashlib.sha256(compact(allocations[0]).encode()).hexdigest()
    binding = member.get('launch_binding') or {}
    native_identity = ((task.get('quota_selection') or {}).get('context', {}).get('plans') or {}).get(attempt['kind']) or {}
    document = {'schema': 'hc-start-intent-v1', 'task': task['id'], 'attempt': attempt['number'],
                'nonce': attempt['nonce'], 'owner': task['owner'], 'owner_epoch': owner_epoch(task),
                'allocation_id': member['allocation_id'], 'allocation_sha256': allocation_sha,
                'target': member['target'], 'labels': member['labels'], 'recipe_sha256': binding.get('recipe_sha256'),
                'selection_source_sha256': (task.get('quota_selection') or {}).get('source', {}).get('sha256'),
                'native_executable': native_identity.get('native_executable'),
                'native_executable_stat': native_identity.get('native_executable_stat'),
                'intent_token_sha256': hashlib.sha256(token.encode()).hexdigest(), 'intent_boot_ticks': ticks,
                'intent_at': at}
    path = Path(root) / task['id'] / ('placement-' + str(attempt['number'])) / (member['allocation_id'] + '.intent.json')
    receipt_path, receipt_sha = receipt(path, document)
    member['hc_start_intent'] = {'path': receipt_path, 'sha256': receipt_sha}
    event_item = {'kind': 'start_intent', 'task_id': task['id'], 'attempt': attempt['number'],
                  'nonce': attempt['nonce'], 'allocation_id': member['allocation_id'],
                  'intent_token_sha256': document['intent_token_sha256'], 'intent_boot_ticks': ticks,
                  'intent_at': at, 'intent_receipt_sha256': receipt_sha,
                  'selection_source_sha256': document['selection_source_sha256'],
                  'recipe_sha256': document['recipe_sha256'], 'allocation_sha256': allocation_sha}
    task['lineage']['index_head'] = tasks.append_lineage_index(root, task['origin'], event_item,
                                                               expected_head=task['lineage']['index_head'])
    attempt['native_start'] = {'state': 'intent', 'intent_token_sha256': document['intent_token_sha256'],
                               'intent_boot_ticks': ticks, 'intent_at': at,
                               'selection_source_sha256': document['selection_source_sha256'],
                               'intent_receipt_sha256': receipt_sha, 'holder': start_holder()}
    return document


def void_start_intent(root, task, attempt, member, proof):
    """Durably record that a journaled start intent never reached `hc run`, and set its receipt aside.

    Only for a caller that can prove it: worker-open before its native call, or group-settle.
    The lineage release is written first, so an interruption never loses the proof.
    """
    import quota
    import tasks
    entries = quota.live_lineage_entries(tasks.read_lineage_index(root, task['origin'])['entries'])
    for entry in entries:
        if (entry.get('kind') == 'start_intent' and entry.get('task_id') == task['id']
                and entry.get('allocation_id') == member['allocation_id']):
            released = {key: entry.get(key) for key in quota._START_IDENTITY}
            task['lineage']['index_head'] = tasks.append_lineage_index(root, task['origin'],
                dict(released, kind='start_intent_released', proof=proof),
                expected_head=task['lineage']['index_head'])
    path = Path(root) / task['id'] / ('placement-' + str(attempt['number'])) / (member['allocation_id'] + '.intent.json')
    if path.exists():
        path.rename(path.with_name(member['allocation_id'] + '.released-' + secrets.token_hex(8) + '.json'))
    member.pop('hc_start_intent', None)
    attempt.pop('native_start', None)


def released_intent_receipts(entries, task, attempt, allocation_id):
    """Intent receipt hashes that a lineage release proves never reached `hc run`.

    A release is written only before the native call, so it also voids a record still naming the
    intent after an interrupted release or settlement.
    """
    return {entry.get('intent_receipt_sha256') for entry in entries
            if entry.get('kind') == 'start_intent_released' and entry.get('allocation_id') == allocation_id
            and entry.get('task_id') == task['id'] and entry.get('attempt') == attempt['number']
            and entry.get('nonce') == attempt.get('nonce')}


def unsaved_start_intent_only(root, task, attempt, member, index):
    """True when the journal and files hold at most a released intent or one no saved record ever named.

    worker-open saves the task and registry with the intent before it can reach `hc run`. So a task
    checkpoint older than the journaled intent, with neither record naming it, proves no native call.
    A leftover intent file without a live journal entry must be the one a release names. The attempt's
    other start entries belong to its worker, so they count against a worker and not against a helper.
    """
    import quota
    entries = index['entries']
    started = [entry for entry in quota.live_lineage_entries(entries) if entry.get('kind') in _LINEAGE_STARTED_KINDS
               and (entry.get('allocation_id') == member['allocation_id']
                    or (member['role'] == 'worker' and entry.get('task_id') == task['id']
                        and entry.get('attempt') == attempt['number']))]
    path = Path(root) / task['id'] / ('placement-' + str(attempt['number'])) / (member['allocation_id'] + '.intent.json')
    if not started:
        if not (path.exists() or path.is_symlink()):
            return True
        released = released_intent_receipts(entries, task, attempt, member['allocation_id'])
        return hashlib.sha256(read_bytes(path)).hexdigest() in released
    intent, head = started[0], (task.get('lineage') or {}).get('index_head')
    if (len(started) != 1 or intent.get('kind') != 'start_intent' or intent.get('task_id') != task['id']
            or intent.get('attempt') != attempt['number'] or intent.get('nonce') != attempt.get('nonce')
            or intent.get('allocation_id') != member['allocation_id'] or head not in index['heads']
            or index['heads'].index(head) >= entries.index(intent)
            or path.is_symlink() or not path.exists()):
        return False
    return hashlib.sha256(read_bytes(path)).hexdigest() == intent.get('intent_receipt_sha256')


def verify_pending_hc_start(root, task, attempt):
    """Check a just-created hc process before publishing its terminal."""
    from types import SimpleNamespace
    import tasks
    member, start = attempt.get('placement') or {}, attempt.get('native_start') or {}
    reference = member.get('hc_start_intent') or {}
    directory_path = Path(root) / task['id'] / ('placement-' + str(attempt['number']))
    path = Path(reference.get('path') or '')
    if path != directory_path / (member['allocation_id'] + '.intent.json'):
        raise ValueError('pending hc intent belongs to another allocation')
    raw = read_bytes(path)
    if hashlib.sha256(raw).hexdigest() != reference.get('sha256'):
        raise ValueError('pending hc intent changed')
    intent = json.loads(raw)
    expected = {'schema': 'hc-start-intent-v1', 'task': task['id'], 'attempt': attempt['number'],
                'nonce': attempt['nonce'], 'owner': task['owner'], 'owner_epoch': owner_epoch(task),
                'allocation_id': member['allocation_id'], 'target': member['target'], 'labels': member['labels'],
                'recipe_sha256': member['launch_binding']['recipe_sha256'],
                'selection_source_sha256': start.get('selection_source_sha256'),
                'intent_token_sha256': start.get('intent_token_sha256'), 'intent_boot_ticks': start.get('intent_boot_ticks'),
                'intent_at': start.get('intent_at')}
    if any(intent.get(key) != value for key, value in expected.items()) or reference['sha256'] != start.get('intent_receipt_sha256'):
        raise ValueError('pending hc intent scope changed')
    entries = tasks.read_lineage_index(root, task['origin'])['entries']
    allocations = [entry for entry in entries if entry.get('kind') == 'allocation_intent'
                   and entry.get('task_id') == task['id'] and entry.get('attempt') == attempt['number']
                   and entry.get('nonce') == attempt['nonce'] and entry.get('allocation_id') == member['allocation_id']]
    intents = [entry for entry in entries if entry.get('kind') == 'start_intent'
               and entry.get('task_id') == task['id'] and entry.get('attempt') == attempt['number']
               and entry.get('nonce') == attempt['nonce'] and entry.get('allocation_id') == member['allocation_id']
               and entry.get('intent_token_sha256') == start.get('intent_token_sha256')
               and entry.get('intent_boot_ticks') == start.get('intent_boot_ticks')
               and entry.get('intent_receipt_sha256') == reference['sha256']]
    if (len(allocations) != 1 or len(intents) != 1
            or hashlib.sha256(compact(allocations[0]).encode()).hexdigest() != intent.get('allocation_sha256')
            or entries.index(allocations[0]) >= entries.index(intents[0])):
        raise ValueError('pending hc intent is not ordered after its allocation')
    check_receipt(member)
    target = member['target']
    args = SimpleNamespace(hc_session=target['session'], herdr_session=None, machine=None,
                           launch_file=Path(member['launch_binding']['path']))
    backend = adapter(task['owner'], args)
    if backend.target != target:
        raise ValueError('pending hc target changed')
    launch = launch_recipe(root, task, attempt, args)
    binding = member['launch_binding']
    if (hashlib.sha256(read_bytes(args.launch_file)).hexdigest() != binding['sha256']
            or hashlib.sha256(compact(launch).encode()).hexdigest() != binding['recipe_sha256']):
        raise ValueError('pending hc recipe changed')
    identity = ((task.get('quota_selection') or {}).get('context', {}).get('plans') or {}).get(attempt['kind']) or {}
    if (intent.get('native_executable') != identity.get('native_executable')
            or intent.get('native_executable_stat') != identity.get('native_executable_stat')):
        raise ValueError('pending hc executable identity changed')
    launcher = None
    if attempt['kind'] == 'codex':
        installed = (attempt.get('launch_plan') or {}).get('installed_codex')
        if not isinstance(installed, dict) or inspect_installed_codex(Path.home()) != installed:
            raise ValueError('pending Codex launcher installation changed')
        launcher = installed['launcher']
    process = attest_live_process(identity.get('native_executable'), identity.get('native_executable_stat'),
                                 launch['argv'], lambda: hc_worker_foreground(backend, member), launcher=launcher,
                                 search_path=(launch.get('env_set') or {}).get('PATH'), cwd=launch.get('cwd'))
    if int(process['start_identity']) <= start['intent_boot_ticks']:
        raise ValueError('pending hc process predates its start intent')
    return process


def hc_process_proof_document(task, attempt, member, process):
    return {'schema': 'hc-process-proof-v1', 'task': task['id'], 'attempt': attempt['number'],
            'nonce': attempt['nonce'], 'allocation_id': member['allocation_id'], 'terminal_id': member['terminal_id'],
            'created_ms': member['created_ms'], 'intent_sha256': member['hc_start_intent']['sha256'],
            'creation_sha256': member['creation_sha256'], 'native_sha256': member['native_sha256'], 'process': process}


def record_hc_process_proof(root, task, attempt, process):
    """Save which process `hc run` started, before any step that can fail while it keeps running.

    The terminal can later show another process with the same binary and arguments that is also
    newer than the intent. Only this PID, start time and executable tell the two apart.
    """
    member = attempt['placement']
    path, digest = same_receipt(creation_path(root, member).with_suffix('.process.json'),
                                hc_process_proof_document(task, attempt, member, process))
    member['hc_process_proof'] = {'path': path, 'sha256': digest}


def read_hc_process_proof(root, task, attempt):
    """Return the process proven right after `hc run`, or None when worker-open saved no proof."""
    member = attempt['placement']
    reference = member.get('hc_process_proof')
    if not reference:
        return None
    if reference.get('path') != str(creation_path(root, member).with_suffix('.process.json')):
        raise ValueError('hc process proof belongs to another allocation')
    raw = read_bytes(reference['path'])
    if hashlib.sha256(raw).hexdigest() != reference.get('sha256'):
        raise ValueError('hc process proof changed')
    document = json.loads(raw)
    process = document.get('process')
    if not isinstance(process, dict) or document != hc_process_proof_document(task, attempt, member, process):
        raise ValueError('hc process proof scope changed')
    return process


def allocation_before_answer(root, member):
    """The registry's entry of an hc allocation that the task records as created, else None.

    worker-open saves the task first. A kill before the registry save leaves the entry as it was before the
    `hc run` answer: another state, and none of the fields that the answer gave. An entry that differs in
    anything else is not that.
    """
    group = read_registry(root)['groups'].get(member.get('group_key')) or {}
    for entry in group.get('members', []):
        if (entry.get('allocation_id') == member['allocation_id']
                and all(member.get(key) == value for key, value in entry.items() if key != 'state')):
            return entry
    return None


def promote_abandoned_start(root, task):
    """Record a native start as unknown when its command was killed before it could save an answer.

    worker-open and worker-start mark a lost answer themselves, but only in an except block, which a kill
    skips. The attempt then keeps its saved intent, and every recovery command refuses it. This writes what
    that except block would have written. It needs the live journaled intent of this allocation, an expired
    start lease, and a start process that is gone. A record from before the holder was saved has only the
    lease; the ledger lock, which a start command holds until it ends, rules out a live one. A start of any
    other shape is left to the caller's own checks. It never starts, stops or releases anything, so the
    attempt still takes no second worker.

    When the answer reached the task and not the registry, the task goes back to the registry's entry. The
    receipt files stay, and recover-start adopts them as after a kill before both saves.
    """
    import quota
    import tasks
    attempt = task['attempts'][-1]
    member, start = attempt.get('placement') or {}, attempt.get('native_start') or {}
    if (start.get('state') == 'intent' and member.get('state') == 'started'
            and (member.get('target') or {}).get('route') == 'hc'):
        before = allocation_before_answer(root, member)
        if before is not None:
            member = attempt['placement'] = before
    # The state that the saved allocation has while its native create runs.
    creating = {'hc': 'creating', 'herdr1': 'ready'}.get((member.get('target') or {}).get('route'))
    if start.get('state') != 'intent' or creating is None or member.get('state') != creating:
        return
    index = tasks.read_lineage_index(root, task['origin'])
    journal = [entry for entry in quota.live_lineage_entries(index['entries'])
               if entry.get('kind') in {'start_intent', 'ambiguous_start', 'start'} and entry.get('task_id') == task['id']
               and entry.get('attempt') == attempt['number'] and entry.get('allocation_id') == member['allocation_id']]
    kinds = [entry['kind'] for entry in journal]
    # A promotion that stopped before its task save has already journaled the unknown start.
    if (kinds not in (['start_intent'], ['start_intent', 'ambiguous_start'])
            or journal[0].get('intent_token_sha256') != start.get('intent_token_sha256')):
        return
    left = START_LEASE_SECONDS - (time.time() - datetime.fromisoformat(start['intent_at']).timestamp())
    if left > 0:
        raise ValueError('the native start is still inside its lease; reconcile it again in %d seconds' % (int(left) + 1))
    holder = start.get('holder')
    if holder is not None:
        if holder['host'] != socket.gethostname():
            raise ValueError('the native start was run on host ' + holder['host'] + '; reconcile it there')
        if hc_worker_is_live(holder):
            raise ValueError('process %d still runs the native start' % holder['pid'])
    head = index['heads'][-1]
    if kinds == ['start_intent']:
        head = tasks.append_lineage_index(root, task['origin'],
            {'kind': 'ambiguous_start', 'task_id': task['id'], 'attempt': attempt['number'],
             'nonce': attempt['nonce'], 'allocation_id': member['allocation_id']},
            expected_head=task['lineage']['index_head'])
    task['lineage']['index_head'] = head
    attempt['start_unknown'] = True
    start['state'] = 'unknown'
    task.pop('quota_selection', None)
    tasks.save_task(root, task)


def unknown_hc_start_intent(root, task, attempt):
    """The journaled intent of an hc start whose creation response was lost, checked against its ledger."""
    import tasks
    member, start = attempt.get('placement') or {}, attempt.get('native_start') or {}
    target, reference = member.get('target') or {}, member.get('hc_start_intent') or {}
    if (target.get('route') != 'hc' or not attempt.get('start_unknown') or start.get('state') != 'unknown'
            or member.get('creation_receipt') or member.get('native_receipt')):
        raise ValueError('reconciliation requires an hc start with a lost creation response')
    path = Path(reference.get('path') or '')
    expected_path = Path(root) / task['id'] / ('placement-' + str(attempt['number'])) / (member['allocation_id'] + '.intent.json')
    if path != expected_path:
        raise ValueError('unknown hc start intent path is foreign')
    raw = read_bytes(path)
    if hashlib.sha256(raw).hexdigest() != reference.get('sha256') or reference.get('sha256') != start.get('intent_receipt_sha256'):
        raise ValueError('unknown hc start intent changed')
    intent = json.loads(raw)
    wanted = {'schema': 'hc-start-intent-v1', 'task': task['id'], 'attempt': attempt['number'],
              'nonce': attempt['nonce'], 'owner': task['owner'], 'owner_epoch': owner_epoch(task),
              'allocation_id': member['allocation_id'], 'target': target, 'labels': member['labels'],
              'intent_token_sha256': start.get('intent_token_sha256'), 'intent_boot_ticks': start.get('intent_boot_ticks'),
              'intent_at': start.get('intent_at'), 'recipe_sha256': (member.get('launch_binding') or {}).get('recipe_sha256'),
              'selection_source_sha256': start.get('selection_source_sha256')}
    if any(intent.get(key) != value for key, value in wanted.items()):
        raise ValueError('unknown hc start intent scope changed')
    entries = tasks.read_lineage_index(root, task['origin'])['entries']
    relevant = [item for item in entries if item.get('task_id') == task['id']
                and item.get('attempt') == attempt['number'] and item.get('nonce') == attempt['nonce']
                and item.get('allocation_id') == member['allocation_id']]
    allocations = [item for item in relevant if item.get('kind') == 'allocation_intent']
    intents = [item for item in relevant if item.get('kind') == 'start_intent'
               and item.get('intent_receipt_sha256') == reference['sha256']]
    unknowns = [item for item in relevant if item.get('kind') == 'ambiguous_start']
    starts = [item for item in entries if item.get('kind') == 'start' and item.get('allocation_id') == member['allocation_id']]
    if (len(allocations) != 1 or len(intents) != 1 or starts or len(unknowns) != 1
            or hashlib.sha256(compact(allocations[0]).encode()).hexdigest() != intent.get('allocation_sha256')
            or not entries.index(allocations[0]) < entries.index(intents[0]) < entries.index(unknowns[0])):
        raise ValueError('unknown hc start has no ordered allocation and intent journal')
    return intent


def labelled_hc_terminals(task, member):
    """(backend, its arguments, the terminals, live or finished, that carry this allocation's labels)."""
    from types import SimpleNamespace
    target = member['target']
    args = SimpleNamespace(hc_session=target['session'], herdr_session=None, machine=None,
                           launch_file=Path(member['launch_binding']['path']))
    backend = adapter(task['owner'], args)
    if backend.target != target:
        raise ValueError('hc target changed')
    return backend, args, [item for item in backend.inventory()['terminals'].values()
                           if all(item.get('labels', {}).get(key) == value for key, value in member['labels'].items())]


def attest_lost_hc_terminal(root, task, attempt, intent, backend, args, item):
    """Prove that this intent's `hc run` created the terminal and that it still runs its first process.

    hc reports as `pid` the process it started in the terminal, and `env` keeps that PID when it
    executes the worker. So a foreground with the same PID is that worker, not a later process with the
    same binary and arguments.
    """
    member = attempt['placement']
    target = member['target']
    if backend.target != target:
        raise ValueError('hc target changed')
    started = datetime.fromisoformat(intent['intent_at'])
    if (started.tzinfo is None or type(item.get('created_ms')) is not int
            or item['created_ms'] < int(started.timestamp() * 1000)):
        raise ValueError('hc terminal creation time predates or cannot bind the intent')
    observed = {**member, 'pane': item['address'], 'terminal_id': item['address'],
                'created_ms': item['created_ms'], 'core_id': target['socket_or_core'],
                'parent': backend.controller}
    recipe = launch_recipe(root, task, attempt, args)
    if hashlib.sha256(compact(recipe).encode()).hexdigest() != intent['recipe_sha256']:
        raise ValueError('hc reconciliation recipe changed')
    if hashlib.sha256(read_bytes(args.launch_file, limit=1024 * 1024)).hexdigest() != member['launch_binding'].get('sha256'):
        raise ValueError('hc reconciliation launch file changed')
    launcher = None
    if attempt['kind'] == 'codex':
        installed = (attempt.get('launch_plan') or {}).get('installed_codex')
        if not isinstance(installed, dict) or inspect_installed_codex(Path.home()) != installed:
            raise ValueError('hc reconciliation Codex launcher changed')
        launcher = installed['launcher']
    process = attest_live_process(intent['native_executable'], intent['native_executable_stat'],
                                 recipe['argv'], lambda: hc_worker_foreground(backend, observed), launcher=launcher,
                                 search_path=(recipe.get('env_set') or {}).get('PATH'), cwd=recipe.get('cwd'),
                                 frozen_start=True)
    if int(process['start_identity']) <= intent['intent_boot_ticks']:
        raise ValueError('hc reconciliation process predates intent')
    if process['pid'] != item.get('pid'):
        raise ValueError('hc terminal runs another process than the one hc started')
    return process


def inspect_hc_unknown_start(root, task, attempt):
    """Inspect a lost hc response without adopting or retrying a worker."""
    intent = unknown_hc_start_intent(root, task, attempt)
    member = attempt['placement']
    result = {'status': 'needs-user', 'reason': 'missing_hc_run_receipt', 'intent_sha256': member['hc_start_intent']['sha256'],
              'task': task['id'], 'attempt': attempt['number'], 'allocation_id': member['allocation_id']}
    try:
        backend, args, matches = labelled_hc_terminals(task, member)
        result['matching_terminals'] = len(matches)
        if len(matches) != 1:
            result['reason'] = 'ambiguous_hc_terminal_inventory'
        else:
            item = matches[0]
            process = attest_lost_hc_terminal(root, task, attempt, intent, backend, args, item)
            result.update(terminal_id=item['address'], created_ms=item['created_ms'], process=process,
                          reason='matched_process_but_missing_hc_run_receipt')
    except (ValueError, OSError, KeyError, TypeError, subprocess.SubprocessError) as error:
        result['reason'] = 'hc_reconciliation_unverified'
        result['detail'] = str(error)[:400]
    result['at'] = datetime.now(timezone.utc).isoformat()
    receipt_path = Path(root) / task['id'] / ('hc-reconciliation-' + secrets.token_hex(16) + '.json')
    result['receipt'], result['receipt_sha256'] = receipt(receipt_path, result)
    return result


def same_receipt(path, document):
    """receipt(), or the identical file that an earlier run wrote before it stopped."""
    if not path.exists():
        return receipt(path, document)
    raw = read_bytes(path)
    if json.loads(raw) != document:
        raise ValueError('a stopped recovery left a different receipt: ' + path.name)
    return str(path), hashlib.sha256(raw).hexdigest()


def lost_hc_creation(root, member, response):
    """The creation document of a lost `hc run` answer whose terminal is attested as `response`.

    worker-open writes the answer to its receipt file before it saves the ledger. A kill between the two
    leaves a genuine receipt that no record names. That file is the document when it cites this start intent
    and names the attested terminal. Otherwise the attested answer is, and same_receipt refuses a file that
    holds anything else.
    """
    answered = {'schema': 'hc-creation-v1', 'intent_sha256': member['hc_start_intent']['sha256']}
    path = creation_path(root, member)
    if path.exists():
        saved = json.loads(read_bytes(path))
        answer = saved.get('native_response') if isinstance(saved, dict) else None
        if (isinstance(answer, dict) and saved == {**answered, 'native_response': answer}
                and all(answer.get(key) == value for key, value in response.items())):
            return saved
    return {**answered, 'native_response': response, 'source': 'attested-terminal'}


def adopt_lost_hc_creation(root, task):
    """Save what worker-open would have saved had the `hc run` answer arrived: creation receipt and process proof.

    Everything is proved from the live terminal first (attest_lost_hc_terminal), and every later refusal
    of recover_hc_start that can be known now is made here, so a refusal writes nothing. The files have
    fixed names and contents, so a run that stopped between the writes is finished by the next one.
    Returns 'receipted' when worker-open itself had written the creation receipt, else 'attested'.
    """
    import tasks
    attempt = task['attempts'][-1]
    member = attempt['placement']
    intent = unknown_hc_start_intent(root, task, attempt)
    registry = read_registry(root)
    group = registry['groups'].get(member.get('group_key'))
    if (group is None or group.get('generation') != member.get('generation') or group.get('state') != 'ready'
            or group.get('reconciliation') or group.get('drift')):
        raise ValueError('a lost creation receipt needs the current ready generation of its group')
    places = [index for index, item in enumerate(group['members']) if item.get('allocation_id') == member['allocation_id']]
    # A run that stopped after the registry save left the adopted fields there and not yet in the task.
    if len(places) != 1 or any(group['members'][places[0]].get(key) != value
                               for key, value in member.items() if key != 'state'):
        raise ValueError('lost creation differs from its registry record')
    if attempt.get('placement_drift'):
        raise ValueError('attempt records a different placement drift')
    if (member.get('role') != 'worker' or member.get('task_id') != task['id'] or member.get('attempt') != attempt['number']
            or member['target'].get('machine_id') or attempt.get('native_started') or attempt['native_start'].get('receipt')):
        raise ValueError('lost creation is not a local worker allocation, or already records a native start')
    backend, args, matches = labelled_hc_terminals(task, member)
    if len(matches) != 1:
        raise ValueError('a lost hc response needs exactly one hc terminal with this allocation')
    item = matches[0]
    process = attest_lost_hc_terminal(root, task, attempt, intent, backend, args, item)
    if allocator_labels(item['labels']) != member['labels']:
        raise ValueError('hc terminal labels differ from this allocation')
    inventory = backend.inventory()
    if group['workspace_id'] in controller_spaces(root, backend, inventory):
        raise ValueError('controller space is forbidden')
    if item['address'] in inventory['panes']:
        raise ValueError('an unpublished recovery terminal is already in the document')
    # The tab write runs after the receipts are saved. Compute it now, so a document it would refuse stops here.
    backend.intent(inventory['document'], group, {**member, 'pane': item['address']})
    status = (backend.call('get', '--json', item['address']).get('status') or {}).get('state')
    if status not in RECOVERABLE_HC_STATUS:
        raise ValueError('recovery requires a live worker whose hc status is idle, done or working')
    response = {key: item[key] for key in ('address', 'name', 'cwd', 'state')}
    creation = lost_hc_creation(root, member, response)
    member['creation_receipt'], member['creation_sha256'] = same_receipt(creation_path(root, member), creation)
    member.update(created_identity(backend, creation['native_response'], member))
    if member['created_ms'] != item['created_ms']:   # worker-open's own readback file may exist too
        raise ValueError('the saved native readback names another terminal')
    member['state'] = 'started'
    validate_record(root, backend, member)
    record_hc_process_proof(root, task, attempt, process)
    attempt.update(pane=member['pane'], terminal_id=member['terminal_id'], watch_required=True)
    group['members'][places[0]] = copy.deepcopy(member)
    save_registry(root, registry)
    tasks.save_task(root, task)
    return 'attested' if 'source' in creation else 'receipted'


def unstarted_hc_reservation(root, task, attempt):
    """An hc or local herdr1 worker allocation reserved before any group, start intent or native run.

    worker-open saves the reserved allocation and its lineage intent before it checks the group;
    when that check refuses, nothing native exists and the selection lease may be renewed.
    """
    import quota
    import tasks
    member = attempt.get('placement') or {}
    target = member.get('target') or {}
    if (target.get('route') not in {'hc', 'herdr1'} or target.get('machine_id') or member.get('role') != 'worker'
            or member.get('task_id') != task['id'] or member.get('attempt') != attempt.get('number')
            or member.get('state') != 'reserved' or member.get('generation') is not None
            or not re.fullmatch(r'[a-f0-9]{32}', str(member.get('allocation_id') or ''))
            or any(member.get(field) for field in ('pane', 'terminal_id', 'workspace_id', 'tab_id', 'creation_receipt',
                                                   'native_receipt', 'hc_start_intent', 'publication_state'))
            or attempt.get('native_start') or attempt.get('native_started') or attempt.get('start_unknown')):
        return False
    directory_path = Path(root) / task['id'] / ('placement-' + str(attempt['number']))
    for suffix in ('.json', '.intent.json', '.native.json', '.start.json'):
        candidate = directory_path / (member['allocation_id'] + suffix)
        if candidate.exists() or candidate.is_symlink():
            return False
    registry = read_registry(root)
    for group in registry['groups'].values():
        for generation in [group, *group.get('history', [])]:
            if any(item.get('allocation_id') == member['allocation_id'] for item in generation.get('members', [])):
                return False
    entries = quota.live_lineage_entries(tasks.read_lineage_index(root, task['origin'])['entries'])
    relevant = [entry for entry in entries if entry.get('allocation_id') == member['allocation_id']]
    return (len(relevant) == 1 and relevant[0].get('kind') == 'allocation_intent'
            and relevant[0].get('task_id') == task['id'] and relevant[0].get('attempt') == attempt['number']
            and relevant[0].get('nonce') == attempt.get('nonce'))


_RESERVED_ABSENT_MEMBER_FIELDS = (
    'pane', 'terminal_id', 'workspace_id', 'tab_id', 'doc_pane', 'labels',
    'creation_receipt', 'creation_sha256', 'native_receipt', 'native_sha256',
    'hc_start_intent', 'hc_process_proof', 'publication_state', 'publication_receipt',
    'created_ms', 'core_id', 'parent', 'pid', 'unused_shell', 'native_pane',
)
_RESERVED_ABSENT_RECORD_FIELDS = (
    'pane', 'terminal_id', 'creation_receipt', 'watch_required',
    'binding_state', 'placement_retired', 'placement_drift',
)
_RESERVED_ABSENT_SUFFIXES = ('.json', '.intent.json', '.native.json', '.start.json', '.process.json')
_LINEAGE_STARTED_KINDS = frozenset({'start_intent', 'ambiguous_start', 'start', 'allocated_shell'})


def unstarted_reserved_placement(root, task, attempt, *, registry=None):
    """True only when an attempt's reserved placement proves no group entry, start intent or creation happened.

    open_allocation saves a reserved worker placement before checking or publishing its group.
    If that group check refuses, nothing native was created and no group member exists, so
    supervision handoff may transfer task ownership without modifying worker-spaces.json.
    """
    import quota
    import tasks
    member = attempt.get('placement')
    if not isinstance(member, dict):
        return False
    target = member.get('target')
    if (not isinstance(target, dict) or target.get('route') not in {'hc', 'herdr1'} or target.get('machine_id')
            or member.get('role') != 'worker'
            or member.get('task_id') != task['id']
            or type(attempt.get('number')) is not int or attempt['number'] < 1
            or member.get('attempt') != attempt['number']
            or member.get('state') != 'reserved' or member.get('generation') is not None
            or not re.fullmatch(r'[a-f0-9]{32}', str(member.get('allocation_id') or ''))
            or not isinstance(member.get('creator_owner'), str) or not member.get('creator_owner')
            or member.get('group_key') != group_key(member['creator_owner'], target)):
        return False
    if any(member.get(field) is not None for field in _RESERVED_ABSENT_MEMBER_FIELDS):
        return False
    if (attempt.get('native_start') is not None or attempt.get('native_started')
            or attempt.get('start_unknown')
            or any(attempt.get(field) for field in _RESERVED_ABSENT_RECORD_FIELDS)):
        return False
    directory_path = Path(root) / task['id'] / ('placement-' + str(attempt['number']))
    for suffix in _RESERVED_ABSENT_SUFFIXES:
        candidate = directory_path / (member['allocation_id'] + suffix)
        if candidate.exists() or candidate.is_symlink():
            return False
    registry = read_registry(root) if registry is None else registry
    group = registry['groups'].get(member['group_key'])
    if group is not None and (group.get('key') != member['group_key']
            or group.get('creator_owner') != member['creator_owner'] or group.get('target') != target):
        return False
    for existing in registry['groups'].values():
        for generation in [existing, *existing.get('history', [])]:
            if any(item.get('allocation_id') == member['allocation_id'] for item in generation.get('members', [])):
                return False
    if task.get('quota_policy') == 'auto-v1':
        origin = task.get('origin')
        if not isinstance(origin, dict):
            return False
        try:
            entries = quota.live_lineage_entries(tasks.read_lineage_index(root, origin)['entries'])
        except FileNotFoundError:
            return False
        if any(entry.get('task_id') == task['id'] and entry.get('attempt') == attempt['number']
               and entry.get('kind') in _LINEAGE_STARTED_KINDS for entry in entries):
            return False
        relevant = [entry for entry in entries if entry.get('allocation_id') == member['allocation_id']]
        return (len(relevant) == 1 and relevant[0].get('kind') == 'allocation_intent'
                and relevant[0].get('task_id') == task['id'] and relevant[0].get('attempt') == attempt['number']
                and relevant[0].get('nonce') == attempt.get('nonce'))
    if isinstance(task.get('origin'), dict):
        try:
            entries = quota.live_lineage_entries(tasks.read_lineage_index(root, task['origin'])['entries'])
        except FileNotFoundError:
            return False
        if any(entry.get('kind') in _LINEAGE_STARTED_KINDS
               and (entry.get('allocation_id') == member['allocation_id']
                    or (entry.get('task_id') == task['id'] and entry.get('attempt') == attempt['number']))
               for entry in entries):
            return False
    return True


RECOVERABLE_HC_STATUS = frozenset({'idle', 'done', 'working'})


def restore_reservation(task, attempt):
    """Give a recovered start its quota reservation back when the same request is registered again."""
    selection = task.get('quota_selection') or {}
    reservation = {'attempt': attempt['number'], 'nonce': attempt['nonce']}
    restored = bool(selection and (selection.get('source') or {}).get('sha256') == attempt['native_start']['selection_source_sha256']
                    and ((selection.get('decision') or {}).get('outcome') or {}).get('selected') == attempt['kind']
                    and selection.get('reservation') in (None, reservation))
    if restored:
        selection['reservation'] = reservation
    return restored


def recover_hc_start(root, task):
    """Finish or release an hc start whose process exists but whose worker-open stopped early.

    worker-open can stop after `hc run` returned and before the terminal was published or the
    start receipt written (2026-12-08: selection lease expiry, hc t52). Everything is checked
    against receipts before any change: the start intent and its lineage order, the creation
    receipt, the registry member, the live terminal identity and, for a live worker, the attested
    native process, which must be the one worker-open proved right after `hc run`. When the `hc run`
    answer itself was lost, adopt_lost_hc_creation first proves and saves both. A live worker
    whose hc status is idle, done or working gets its tab published, its start receipt written and its
    reservation restored. A publication that timed out is never repeated: the start is recorded
    with or without its tab. A finished terminal only releases the group, and the attempt stays an
    unknown start for an owner decision. Without a saved process proof a live process could be
    another one, so nothing is adopted or published and the owner decides. The group returns to
    ready only when its sole displacement is this unpublished terminal. It never runs, kills,
    moves or removes a terminal.
    """
    from types import SimpleNamespace
    import tasks
    if task.get('quota_policy') != 'auto-v1' or not task.get('attempts') or not task.get('origin'):
        raise ValueError('start recovery requires an auto-v1 attempt')
    if task.get('state') not in {'starting', 'running', 'needs-user'}:
        raise ValueError('start recovery requires a starting, running or needs-user task')
    attempt = task['attempts'][-1]
    created = attempt.get('placement') or {}
    lost_answer = (created.get('state') == 'creating' and not created.get('creation_receipt')
                   and bool(attempt.get('start_unknown')))
    creation = adopt_lost_hc_creation(root, task) if lost_answer else 'receipted'
    member = attempt.get('placement') or {}
    target = member.get('target') or {}
    start = attempt.get('native_start') or {}
    if (target.get('route') != 'hc' or target.get('machine_id') or member.get('role') != 'worker'
            or member.get('task_id') != task['id'] or member.get('attempt') != attempt.get('number')
            or member.get('state') != 'started' or not member.get('creation_receipt')
            or attempt.get('native_started') or start.get('receipt')):
        raise ValueError('start recovery requires a created hc worker allocation without a start receipt')
    ambiguous = start.get('state') == 'unknown'
    if start.get('state') not in {'intent', 'unknown'} or bool(attempt.get('start_unknown')) != ambiguous:
        raise ValueError('start recovery requires a journaled start intent')
    reference = member.get('hc_start_intent') or {}
    directory_path = Path(root) / task['id'] / ('placement-' + str(attempt['number']))
    intent_path = Path(reference.get('path') or '')
    if intent_path != directory_path / (member['allocation_id'] + '.intent.json'):
        raise ValueError('recovery start intent belongs to another allocation')
    raw = read_bytes(intent_path)
    if hashlib.sha256(raw).hexdigest() != reference.get('sha256') or reference.get('sha256') != start.get('intent_receipt_sha256'):
        raise ValueError('recovery start intent changed')
    intent = json.loads(raw)
    binding = member.get('launch_binding') or {}
    wanted = {'schema': 'hc-start-intent-v1', 'task': task['id'], 'attempt': attempt['number'],
              'nonce': attempt['nonce'], 'owner': task['owner'], 'owner_epoch': owner_epoch(task),
              'allocation_id': member['allocation_id'], 'target': target, 'labels': member.get('labels'),
              'recipe_sha256': binding.get('recipe_sha256'), 'selection_source_sha256': start.get('selection_source_sha256'),
              'intent_token_sha256': start.get('intent_token_sha256'), 'intent_boot_ticks': start.get('intent_boot_ticks'),
              'intent_at': start.get('intent_at')}
    if (any(intent.get(key) != value for key, value in wanted.items())
            or not isinstance(intent.get('native_executable'), str) or type(intent.get('intent_boot_ticks')) is not int):
        raise ValueError('recovery start intent scope changed')
    entries = tasks.read_lineage_index(root, task['origin'])['entries']
    relevant = [entry for entry in entries if entry.get('task_id') == task['id']
                and entry.get('attempt') == attempt['number'] and entry.get('nonce') == attempt['nonce']
                and entry.get('allocation_id') == member['allocation_id']]
    allocations = [entry for entry in relevant if entry.get('kind') == 'allocation_intent']
    intents = [entry for entry in relevant if entry.get('kind') == 'start_intent'
               and entry.get('intent_token_sha256') == start.get('intent_token_sha256')
               and entry.get('intent_boot_ticks') == start.get('intent_boot_ticks')
               and entry.get('intent_receipt_sha256') == reference['sha256']]
    unknowns = [entry for entry in relevant if entry.get('kind') == 'ambiguous_start']
    starts = [entry for entry in entries if entry.get('kind') == 'start' and entry.get('allocation_id') == member['allocation_id']]
    if (len(allocations) != 1 or len(intents) != 1 or starts or len(unknowns) != (1 if ambiguous else 0)
            or hashlib.sha256(compact(allocations[0]).encode()).hexdigest() != intent.get('allocation_sha256')
            or not entries.index(allocations[0]) < entries.index(intents[0])
            or (ambiguous and not entries.index(intents[0]) < entries.index(unknowns[0]))):
        raise ValueError('recovery start has no ordered allocation and intent journal')
    check_receipt(member)
    registry = read_registry(root)
    group = registry['groups'].get(member.get('group_key'))
    if group is None or group.get('generation') != member.get('generation') or group.get('reconciliation'):
        raise ValueError('recovery requires the current, unreconciled generation of its group')
    matches = [item for item in group['members'] if item.get('allocation_id') == member['allocation_id']]
    # worker-open saves the process proof in the task first; a kill before the registry save leaves it there alone.
    # read_hc_process_proof checks it below, before anything is adopted.
    if member.get('hc_process_proof'):
        for item in matches:
            item.setdefault('hc_process_proof', member['hc_process_proof'])
    # The registry alone records publication progress (recorded_publication_state); every other
    # field of the allocation must equal the attempt's own receipt.
    progress = {'publication_state', 'publication_receipt'}
    if (len(matches) != 1 or member.get('publication_state') not in {'not-started', 'started'}
            or {k: v for k, v in matches[0].items() if k not in progress}
            != {k: v for k, v in member.items() if k not in progress}):
        raise ValueError('recovery allocation differs from its registry receipt')
    registered = matches[0]
    publication = recorded_publication_state(group, member)
    if publication not in {'not-started', 'started'}:
        raise ValueError('recovery requires an unfinished publication')
    unpublished = {'allocation_id': member['allocation_id'], 'pane': member['pane'], 'workspace_id': None, 'tab_id': None}
    prior_group = {'state': group.get('state'), 'drift': copy.deepcopy(group.get('drift'))}
    if group.get('state') == 'displaced':
        if group.get('drift') != unpublished:
            raise ValueError('group displacement is not this unpublished allocation')
    elif group.get('state') != 'ready' or group.get('drift'):
        raise ValueError('recovery requires a ready group or one displaced only by this allocation')
    if attempt.get('placement_drift') not in (None, unpublished):
        raise ValueError('attempt records a different placement drift')
    args = SimpleNamespace(hc_session=target['session'], herdr_session=None, machine=None,
                           launch_file=Path(binding.get('path') or ''))
    backend = adapter(task['owner'], args)
    if backend.target != target:
        raise ValueError('recovery hc target changed')
    validate_record(root, backend, member)
    launch = launch_recipe(root, task, attempt, args, started=True)
    if (hashlib.sha256(read_bytes(args.launch_file, limit=1024 * 1024)).hexdigest() != binding.get('sha256')
            or hashlib.sha256(compact(launch).encode()).hexdigest() != binding.get('recipe_sha256')):
        raise ValueError('recovery launch binding changed')
    inventory = backend.inventory()
    if group['workspace_id'] in controller_spaces(root, backend, inventory):
        raise ValueError('controller space is forbidden')
    terminal = backend.verify_terminal(member)
    if publication == 'not-started' and member['pane'] in inventory['panes']:
        raise ValueError('an unpublished recovery terminal is already in the document')
    status = (terminal.get('status') or {}).get('state')
    launcher = None
    if attempt['kind'] == 'codex':
        installed = (attempt.get('launch_plan') or {}).get('installed_codex')
        if not isinstance(installed, dict) or inspect_installed_codex(Path.home()) != installed:
            raise ValueError('recovery Codex launcher installation changed')
        launcher = installed['launcher']
    def attest():
        proof = attest_live_process(intent['native_executable'], intent.get('native_executable_stat'),
                                    launch['argv'], lambda: hc_worker_foreground(backend, member), launcher=launcher,
                                    search_path=(launch.get('env_set') or {}).get('PATH'), cwd=launch.get('cwd'),
                                    frozen_start=True)
        if int(proof['start_identity']) <= intent['intent_boot_ticks']:
            raise ValueError('recovery process predates its start intent')
        return proof
    if terminal.get('state') == 'live':
        proven = read_hc_process_proof(root, task, attempt)
        if proven is None:
            process, outcome = None, 'unproven'
        else:
            if status not in RECOVERABLE_HC_STATUS:
                raise ValueError('recovery requires a live worker whose hc status is idle, done or working')
            process, outcome = attest(), 'started'
            if process != proven:
                raise ValueError('recovery found another process than the one proven after hc run')
    elif terminal.get('state') == 'finished' and publication == 'not-started':
        process, outcome = None, 'finished'
    else:
        raise ValueError('recovery terminal is neither live nor an unpublished finished terminal')
    def recheck_ledger():
        current = ledger_task(root, task['id'])
        latest = (current.get('attempts') or [{}])[-1]
        if (current.get('owner') != task['owner'] or owner_epoch(current) != owner_epoch(task)
                or latest.get('number') != attempt['number'] or latest.get('nonce') != attempt['nonce']
                or latest.get('placement') != member or latest.get('native_start') != start):
            raise ValueError('recovery owner, attempt or allocation changed')
    def recheck():
        recheck_ledger()
        if (backend.verify_terminal(member).get('state') != 'live'
                or attest() != process):
            raise ValueError('recovery process changed before publication')
    result = {'schema': 'hc-start-recovery-v1', 'task': task['id'], 'attempt': attempt['number'],
              'nonce': attempt['nonce'], 'allocation_id': member['allocation_id'], 'terminal_id': member['terminal_id'],
              'created_ms': member['created_ms'], 'outcome': outcome, 'hc_status': status,
              'intent_sha256': reference['sha256'], 'creation_sha256': member['creation_sha256'],
              'prior_native_start': start.get('state'), 'prior_publication_state': publication,
              'prior_group': prior_group, 'group_key': group['key'], 'generation': group['generation'],
              'creation': creation}
    if outcome == 'started':
        result['layout'] = 'absent' if publication == 'started' and member['pane'] not in inventory['panes'] else 'placed'
        if result['layout'] == 'placed':
            backend.dispatch_recheck = recheck
            inventory = reconcile_publication(root, registry, group, registered, backend, inventory)
            registered['publication_state'] = 'done'
            item = backend.locate(registered, inventory)
            if item is None or item.get('workspace_id') != member['workspace_id'] or item.get('tab_id') != member['tab_id']:
                raise ValueError('recovery publication readback differs')
        if attest() != process:
            raise ValueError('recovery process changed during publication')
        # The publication callback runs only before a document write, and not every recovery writes one.
        recheck_ledger()
        start_doc = {'schema': 'hc-native-start-v1', 'task': task['id'], 'attempt': attempt['number'],
                     'nonce': attempt['nonce'], 'allocation_id': member['allocation_id'],
                     'terminal_id': member['terminal_id'], 'created_ms': member['created_ms'],
                     'intent_sha256': reference['sha256'], 'creation_sha256': member['creation_sha256'],
                     'recipe_sha256': binding['recipe_sha256'],
                     'selection_source_sha256': start['selection_source_sha256'],
                     'native_executable': intent['native_executable'],
                     'native_executable_stat': intent['native_executable_stat'], 'process': process}
        start_receipt, start_sha = receipt(directory_path / (member['allocation_id'] + '.start.json'), start_doc)
        task['lineage']['index_head'] = tasks.append_lineage_index(root, task['origin'],
            {'kind': 'start', 'task_id': task['id'], 'attempt': attempt['number'], 'nonce': attempt['nonce'],
             'allocation_id': member['allocation_id'], 'start_receipt_sha256': start_sha},
            expected_head=task['lineage']['index_head'])
        registered['state'] = 'ready'
        result['publication'] = registered.get('publication_receipt')
        attempt['placement'] = copy.deepcopy(registered)
        attempt['native_start'] = dict(start, state='started', receipt=start_receipt, receipt_sha256=start_sha)
        attempt['native_started'] = True
        attempt['binding_state'] = 'native_started'
        attempt['watch_required'] = True
        attempt.pop('start_unknown', None)
        result.update(process=process, start_receipt=start_receipt, start_receipt_sha256=start_sha,
                      reservation_restored=restore_reservation(task, attempt))
        save_registry(root, registry)
        tasks.save_task(root, task)
    if outcome != 'unproven' and group['state'] == 'displaced':
        group['state'] = 'ready'
        group.pop('drift', None)
        try:
            reconcile_group(root, registry, group, backend, backend.inventory())
        except ValueError as error:
            # reconcile_group saved any other displacement it found; this start stays receipted.
            if outcome != 'started':
                raise
            result['group_error'] = str(error)
        else:
            save_registry(root, registry)
    if outcome != 'unproven':
        attempt.pop('placement_drift', None)
    result['group_state'] = group['state']
    result['at'] = datetime.now(timezone.utc).isoformat()
    receipt_path = Path(root) / task['id'] / ('hc-start-recovery-' + secrets.token_hex(16) + '.json')
    result['receipt'], result['receipt_sha256'] = receipt(receipt_path, result)
    return result


def unknown_herdr1_start(root, task, attempt):
    """Check the record and journal of a herdr1 start whose `agent start` answer was lost; return its journaled intent."""
    import tasks
    member, start = attempt.get('placement') or {}, attempt.get('native_start') or {}
    target = member.get('target') or {}
    if (target.get('route') != 'herdr1' or target.get('machine_id') or member.get('role') != 'worker'
            or member.get('task_id') != task['id'] or member.get('attempt') != attempt.get('number')
            or member.get('state') != 'ready' or not member.get('unused_shell')
            or not attempt.get('start_unknown') or start.get('state') != 'unknown'
            or attempt.get('native_started') or start.get('receipt')):
        raise ValueError('recovery requires an unknown herdr1 start of a receipted local worker shell')
    if started_owner_epoch(task, attempt) != owner_epoch(task):
        raise ValueError('the unknown start belongs to another owner epoch')
    entries = tasks.read_lineage_index(root, task['origin'])['entries']
    relevant = [entry for entry in entries if entry.get('task_id') == task['id']
                and entry.get('attempt') == attempt['number'] and entry.get('nonce') == attempt['nonce']
                and entry.get('allocation_id') == member['allocation_id']]
    wanted = {'intent_token_sha256': start.get('intent_token_sha256'), 'intent_boot_ticks': start.get('intent_boot_ticks'),
              'intent_at': start.get('intent_at'), 'selection_source_sha256': start.get('selection_source_sha256'),
              'recipe_sha256': (member.get('launch_binding') or {}).get('recipe_sha256'), 'shell_proof_sha256': hashlib.sha256(compact(member['unused_shell']).encode()).hexdigest()}
    journal = [entry for entry in relevant if entry.get('kind') in
               {'allocation_intent', 'allocated_shell', 'start_intent', 'ambiguous_start', 'start'}]
    if ([entry['kind'] for entry in journal] != ['allocation_intent', 'allocated_shell', 'start_intent', 'ambiguous_start']
            or any(journal[2].get(key) != value for key, value in wanted.items())):
        raise ValueError('the unknown start has no ordered allocation, shell and intent journal')
    intent = journal[2]
    if not isinstance(intent.get('native_executable'), str) or not intent.get('native_executable_stat'):
        raise ValueError('the start intent names no native executable; only the owner can decide')
    return intent


def attest_herdr1_start(root, task, attempt, intent):
    """Prove that the pane's foreground is the worker this intent started, from its receipted shell."""
    from types import SimpleNamespace
    procid.require_linux('the herdr1 managed start proof')
    member = attempt['placement']
    target, binding, shell = member['target'], member['launch_binding'], member['unused_shell']
    args = SimpleNamespace(hc_session=None, herdr_session=target['session'], machine=None,
                           launch_file=Path(binding.get('path') or ''))
    backend = adapter(task['owner'], args)
    validate_binding(root, task, attempt, member['pane'], member['terminal_id'], backend=backend)
    launch = launch_recipe(root, task, attempt, args, started=True)
    if (hashlib.sha256(read_bytes(args.launch_file, limit=1024 * 1024)).hexdigest() != binding.get('sha256')
            or hashlib.sha256(compact(launch).encode()).hexdigest() != binding.get('recipe_sha256')):
        raise ValueError('recovery launch binding changed')
    launcher = None
    if attempt['kind'] == 'codex':
        installed = (attempt.get('launch_plan') or {}).get('installed_codex')
        if not isinstance(installed, dict) or inspect_installed_codex(Path.home()) != installed:
            raise ValueError('recovery Codex launcher installation changed')
        launcher = installed['launcher']
    info = backend.call('pane', 'process-info', '--pane', member['native_pane'])['result']['process_info']
    if info.get('shell_pid') != shell['pid'] or procid.start_identity(shell['pid']) != shell['start_identity']:
        raise ValueError('the pane shell is not the one the worker was started from')
    process = attest_live_process(intent['native_executable'], intent['native_executable_stat'], launch['argv'],
                                 lambda: native_worker_foreground(backend, member), launcher=launcher,
                                 search_path=(launch.get('env_set') or {}).get('PATH'), cwd=launch.get('cwd'),
                                 frozen_start=True)
    if int(process['start_identity']) <= intent['intent_boot_ticks']:
        raise ValueError('recovery process predates its start intent')
    return process


def inspect_herdr1_unknown_start(root, task, attempt):
    """Report whether a lost herdr1 start left its worker running, without adopting or retrying it."""
    intent = unknown_herdr1_start(root, task, attempt)
    member = attempt['placement']
    result = {'schema': 'herdr1-start-reconciliation-v1', 'status': 'needs-user', 'task': task['id'],
              'attempt': attempt['number'], 'allocation_id': member['allocation_id'], 'terminal_id': member['terminal_id']}
    try:
        result.update(process=attest_herdr1_start(root, task, attempt, intent),
                      reason='matched_process_without_start_receipt')
    except (ValueError, OSError, KeyError, TypeError, subprocess.SubprocessError) as error:
        result.update(reason='herdr1_reconciliation_unverified', detail=str(error)[:400])
    result['at'] = datetime.now(timezone.utc).isoformat()
    path = Path(root) / task['id'] / ('herdr1-reconciliation-' + secrets.token_hex(16) + '.json')
    result['receipt'], result['receipt_sha256'] = receipt(path, result)
    return result


def recover_herdr1_start(root, task):
    """Write the start receipt of a herdr1 worker that runs although worker-start lost its answer.

    worker-start gives up when `agent start` times out or fails, and the worker can keep running
    (2026-12-06, four tasks). The journal must show this allocation's shell and start intent, then the
    lost start, and nothing later. The live process must be what that intent describes
    (attest_herdr1_start). Any difference refuses and changes nothing. It never starts, stops or
    types into a pane. A run that stopped after the start receipt was written is refused by the next
    one, and the owner decides.
    """
    import tasks
    if task.get('quota_policy') != 'auto-v1' or not task.get('attempts') or not task.get('origin'):
        raise ValueError('start recovery requires an auto-v1 attempt')
    if task.get('state') not in {'starting', 'running', 'needs-user'}:
        raise ValueError('start recovery requires a starting, running or needs-user task')
    attempt = task['attempts'][-1]
    intent = unknown_herdr1_start(root, task, attempt)
    process = attest_herdr1_start(root, task, attempt, intent)
    member, start = attempt['placement'], attempt['native_start']
    document = {'schema': 'native-start-v1', 'task': task['id'], 'attempt': attempt['number'],
                'nonce': attempt['nonce'], 'allocation_id': member['allocation_id'],
                **{key: intent[key] for key in ('intent_token_sha256', 'intent_boot_ticks', 'intent_at',
                                                'selection_source_sha256', 'recipe_sha256', 'shell_proof_sha256')},
                'response': None, 'process': process}
    path = Path(root) / task['id'] / ('placement-' + str(attempt['number'])) / (member['allocation_id'] + '.start.json')
    start_receipt, start_sha = receipt(path, document)
    task['lineage']['index_head'] = tasks.append_lineage_index(root, task['origin'],
        {'kind': 'start', 'task_id': task['id'], 'attempt': attempt['number'], 'nonce': attempt['nonce'],
         'allocation_id': member['allocation_id'], 'start_receipt_sha256': start_sha},
        expected_head=task['lineage']['index_head'])
    attempt['native_start'] = dict(start, state='started', receipt=start_receipt, receipt_sha256=start_sha)
    attempt['native_started'] = True
    attempt['binding_state'] = 'native_started'
    attempt.pop('start_unknown')
    result = {'schema': 'herdr1-start-recovery-v1', 'task': task['id'], 'attempt': attempt['number'],
              'nonce': attempt['nonce'], 'allocation_id': member['allocation_id'], 'pane': member['pane'],
              'terminal_id': member['terminal_id'], 'outcome': 'started', 'process': process,
              'start_receipt': start_receipt, 'start_receipt_sha256': start_sha,
              'reservation_restored': restore_reservation(task, attempt),
              'at': datetime.now(timezone.utc).isoformat()}
    tasks.save_task(root, task)
    receipt_path = Path(root) / task['id'] / ('herdr1-start-recovery-' + secrets.token_hex(16) + '.json')
    result['receipt'], result['receipt_sha256'] = receipt(receipt_path, result)
    return result


def recheck_dispatch(root, original, attempt, args):
    """Re-read current ledger authority immediately before a native mutation."""
    import quota
    current = ledger_task(root, original['id'])
    if current.get('owner') != original.get('owner') or owner_epoch(current) != owner_epoch(original):
        raise ValueError('dispatch owner or epoch changed')
    attempts = current.get('attempts') or []
    if (not attempts or attempts[-1].get('number') != attempt.get('number')
            or attempts[-1].get('nonce') != attempt.get('nonce')):
        raise ValueError('dispatch attempt or nonce changed')
    actual = attempts[-1]
    kind = getattr(args, 'kind', None) or actual.get('kind')
    if kind == 'shell':
        kind = actual.get('kind')
    stop = quota.dispatch_gate(current, kind, int(datetime.now(timezone.utc).timestamp()))
    if stop:
        raise ValueError(stop)
    context = actual.get('execution_context') or {}
    if context.get('execution_cwd') != current.get('cwd'):
        raise ValueError('active attempt execution cwd changed')
    if current.get('workspace_mode') == 'repository_write':
        verify_workspace_binding(root, current, Path.home())
    if kind == 'codex':
        profile = actual.get('profile')
        if profile not in {'common', 'dev', 'cos', 'writing'}:
            raise ValueError('Codex dispatch requires a recorded profile')
        config = Path.home() / '.agents/codex-homes' / profile / 'config.toml'
        trust = codex_trust_evidence(Path(current['cwd']), Path.home(), config)
        if actual.get('kind') == 'codex' and trust != context.get('codex_trust'):
            raise ValueError('Codex trust or repository facts changed since reservation')
    if kind == 'agy':
        import agy
        agy.verify_frozen_plan(root, current, actual, owner_epoch(current))
    if current.get('quota_policy') == 'auto-v1':
        verifier = globals().get('verify_auto_dispatch')
        if verifier is None or verifier(root, current, actual, args) is not True:
            raise ValueError('current quota selection verification is unavailable')
    if current.get('denied_operations'):
        verifier = globals().get('verify_continuation_dispatch')
        if verifier is None or verifier(root, current, args) is not True:
            raise ValueError('continuation dispatch requires current exclusion and scope verification')
    return True


def open_allocation(root, task, args, save_task):
    attempt = task['attempts'][-1]
    helper = args.command == 'helper-open'
    authorization=None
    if helper:
        backend,authorization=authorize_helper_caller(root,task,args,'helper-open')
    else:
        backend = adapter(task['owner'], args)
    backend.dispatch_recheck = lambda: recheck_dispatch(root, task, attempt, args)
    route = 'herdr1' if attempt.get('route', 'herdr') == 'herdr' else attempt['route']
    if route != backend.target['route']:
        raise ValueError('allocation route differs from reserved attempt')
    # Local adapters already require the controller's own endpoint, so only a saved machine can cross here.
    # A helper may hold a visual proof, which authenticates Herdr 1 but derives no route.
    crossed = (backend.target['machine_id'] and backend.proof.get('method') == 'hc-foreground-ancestry' if helper
               else derive_route(backend.proof)['route'] != backend.target['route'])
    if crossed:
        raise ValueError('an hc controller cannot dispatch to a saved Herdr 1 machine')
    if task.get('quota_policy') == 'auto-v1' and isinstance(backend, Hc) and helper:
        raise ValueError('hc helper native-start verification is unavailable')
    recipe = launch_recipe(root, task, attempt, args, helper, authorization)
    launch_binding = None
    if task.get('quota_policy') == 'auto-v1':
        raw = read_bytes(args.launch_file, limit=1024 * 1024)
        if (launch_recipe(root, task, attempt, args, helper, authorization) != recipe
                or read_bytes(args.launch_file, limit=1024 * 1024) != raw):
            raise ValueError('allocation launch file changed during verification')
        launch_binding = {'path': str(args.launch_file), 'sha256': hashlib.sha256(raw).hexdigest(),
                          'recipe_sha256': hashlib.sha256(compact(recipe).encode()).hexdigest()}
    allocation_cwd=task['cwd']
    remote_cwd=getattr(args,'remote_cwd',None)
    if backend.target['machine_id']:
        if not remote_cwd:
            raise ValueError('saved-machine allocation requires explicit --remote-cwd')
        remote=PurePosixPath(remote_cwd)
        if not remote.is_absolute() or str(remote)!=remote_cwd or '..' in remote.parts or str(remote)=='/':
            raise ValueError('remote cwd must be a normalized absolute POSIX directory')
        allocation_cwd=remote_cwd
        backend.anchor_cwd=str(remote.parent)
        if recipe:
            recipe['env_set']={key:value for key,value in recipe['env_set'].items() if not key.startswith('COS_')}
            recipe['env_unset']=list(dict.fromkeys([*recipe['env_unset'],
                'COS_WORKER_TASK_ID','COS_WORKER_ATTEMPT','COS_CONTROLLER_PANE','COS_CONTROLLER_SESSION','COS_STATE_DIR']))
    elif remote_cwd:
        raise ValueError('--remote-cwd is only for saved-machine placement')
    registry = read_registry(root)
    for old in registry['groups'].values():
        if (old['creator_owner'] == task['owner'] and old['target']['route'] == backend.target['route']
                and old['target']['session'] == backend.target['session'] and not old['target']['machine_id']
                and old['target']['socket_or_core'] != backend.target['socket_or_core']):
            raise ValueError('controller target was replaced; never redirect an existing owner')
    key = group_key(task['owner'], backend.target)
    inventory = backend.inventory()
    if helper:
        ordinal = getattr(args, 'ordinal', None)
        helpers = attempt.setdefault('helpers', [])
        if ordinal is None:
            pending = [h for h in helpers if h.get('placement', {}).get('state') in {'reserved', 'creating', 'started'}]
            ordinal = pending[-1]['ordinal'] if pending else attempt.get('next_helper_ordinal', 1)
        record = next((h for h in helpers if h.get('ordinal') == ordinal), None)
        requested=dict(kind=args.kind,agent_name=args.agent_name,recipe=None)
        if args.launch_file:
            requested['recipe']=dict(path=str(args.launch_file),sha256=hashlib.sha256(read_bytes(args.launch_file)).hexdigest())
        if record is not None and record.get('helper_request') != requested:
            raise ValueError('existing helper ordinal has a different kind/name/recipe')
        if record is None:
            if ordinal != attempt.get('next_helper_ordinal', 1):
                raise ValueError('helper ordinal must be the next reserved ordinal')
            record = dict(ordinal=ordinal, kind=getattr(args, 'kind', None) or 'shell',
                          agent=getattr(args, 'agent_name', None),helper_request=requested)
            helpers.append(record)
            attempt['next_helper_ordinal'] = ordinal+1
        if authorization:
            authorization.recheck()
            record['helper_audit']=authorization.audit()
            if authorization.delegated and authorization.authority_source=='placement' and not attempt.get('helper_native_epoch'):
                attempt['helper_native_epoch']=dict(owner_epoch=owner_epoch(task),
                    worker_receipt_sha256=attempt['placement']['creation_sha256'],
                    worker=snapshot_identity(authorization.worker_native))
    else:
        record = attempt
    member = record.get('placement')
    if member and task.get('quota_policy') == 'auto-v1' and member.get('launch_binding') != launch_binding:
        raise ValueError('allocation launch binding differs from its immutable recipe')
    if member and member.get('generation') is not None:
        if member['target'] != backend.target:
            raise ValueError('allocation target differs from immutable placement')
        if member.get('cwd') != allocation_cwd:
            raise ValueError('allocation cwd differs from immutable placement')
        group = history_group(registry, member['group_key'], member['generation'])
        if member.get('state') in {'creating', 'started'}:
            if isinstance(backend,Hc):
                member['publication_state']=recorded_publication_state(group,member)
            recover_creation(root, backend, member)
            group['members'] = [member if m['allocation_id'] == member['allocation_id'] else m for m in group['members']]
            record['watch_required'] = isinstance(backend, Hc)
            save_task(root, task)
            save_registry(root, registry)
            if isinstance(backend, Hc):
                inventory=reconcile_publication(root,registry,group,member,backend,backend.inventory())
            elif task.get('quota_policy') == 'auto-v1':
                member['unused_shell'] = capture_unused_shell(backend, member)
            member['state'] = 'ready'
            save_task(root, task)
            save_registry(root, registry)
        if member.get('pane'):
            validate_record(root, backend, member)
            if (task.get('quota_policy') == 'auto-v1' and isinstance(backend, Herdr)
                    and not member.get('unused_shell')):
                raise ValueError('allocated shell receipt is missing; reconcile before reuse')
            try:
                state = reconcile_group(root, registry, group, backend, inventory)
            except ValueError:
                if group.get('drift', {}).get('allocation_id') == member['allocation_id']:
                    record['placement_drift'] = copy.deepcopy(group['drift'])
                    save_task(root, task)
                raise
            item = backend.locate(member, inventory)
            if state != 'ready' or item is None:
                raise ValueError('old allocation is gone; reconcile attempt before explicit retry')
            if member['state'] != 'ready':
                raise ValueError('recorded native process needs publication reconciliation; never run again')
            return dict(placement=member, helper=record if helper else None, already_open=True, process_created=False)
        if member.get('state') != 'reserved':
            raise ValueError('ambiguous allocation intent; never duplicate native creation')
    elif member is None:
        member = dict(allocation_id=secrets.token_hex(16), group_key=key, generation=None,
            role='helper' if helper else 'worker', task_id=task['id'], attempt=attempt['number'],
            creator_owner=task['owner'], target=backend.target, state='reserved',
            cwd=allocation_cwd,
            label=task['id']+'-'+str(attempt['number'])+('-helper'+str(record['ordinal']) if helper else '-worker'),
            agent_name=(record.get('agent') or ('cos-h-'+secrets.token_hex(8))) if helper else attempt['agent'],
            kind=record['kind'])
        if isinstance(backend, Hc):
            member['label'] = worker_tab_name(task, record if helper else None)
        if launch_binding:
            member['launch_binding'] = launch_binding
        record['placement'] = member
        if task.get('quota_policy') == 'auto-v1' and not helper:
            import tasks
            task['lineage']['index_head'] = tasks.append_lineage_index(root, task['origin'],
                {'kind': 'allocation_intent', 'task_id': task['id'], 'attempt': attempt['number'],
                 'nonce': attempt['nonce'], 'allocation_id': member['allocation_id']},
                expected_head=task['lineage']['index_head'])
            tasks.advance_selection(root, task)
        if helper:
            member['creation_audit']=record.get('helper_audit')
        else:
            record_controller_authority(root,task,member,backend)
        save_task(root, task)
    group = registry['groups'].get(key)
    if group:
        if group['creator_owner'] != task['owner']:
            raise ValueError('foreign creator cannot own this group')
        if group['state']=='displaced' and group.get('reconciliation'):
            validate_reconciliation(root,group,backend)
            group = new_group(root, registry, key, task, backend, group)
        else:
            if recover_group(root, registry, group, backend) is False:
                group = new_group(root, registry, key, task, backend, registry['groups'].get(group['key']))
            else:
                inventory = backend.inventory()
                state = reconcile_group(root, registry, group, backend, inventory)
                if state == 'missing':
                    group = new_group(root, registry, key, task, backend, group)
    else:
        group = new_group(root, registry, key, task, backend)
    if task.get('quota_policy') == 'auto-v1' and not helper:
        import tasks
        tasks.verify_current_selection(root, task, allow_reserved=True)
    member.update(generation=group['generation'], workspace_id=group['workspace_id'])
    if isinstance(backend, Hc):
        member.update(tab_id='cos-tab-'+member['allocation_id'], doc_pane='cos-pane-'+member['allocation_id'])
        member['labels'] = backend.labels(group, member)
        member['expected_parent'] = backend.controller
        member['publication_state']='not-started'
        member['expected_argv'] = (['/usr/bin/env', *[arg for key in recipe['env_unset'] for arg in ['-u', key]],
            *[key+'='+value for key,value in recipe['env_set'].items()], *recipe['argv']] if recipe else None)
        # Collision checks precede run, including foreign labeled terminals outside the document.
        current = backend.inventory()
        if (any(t.get('labels', {}).get('herdr.tab') == member['tab_id'] for t in current['terminals'].values())
                or any(t['id'] == member['tab_id'] for s in current['document']['spaces'] for t in s['tabs'])):
            raise ValueError('reserved tab ID collides with a foreign object')
    if task.get('quota_policy') == 'auto-v1' and isinstance(backend, Herdr):
        # Refused before the member is recorded or created: its shell proof reads Linux /proc.
        procid.require_linux('the herdr1 managed start proof')
    member.update(state='creating', creating_at=int(time.time()))
    group['state'] = 'ready'
    group['members'].append(member)
    if task.get('quota_policy') == 'auto-v1' and not helper:
        tasks.advance_selection(root, task, pending_allocation=member['allocation_id'])
        args._pending_allocation = member['allocation_id']
    path = Path(root) / task['id'] / ('placement-'+str(attempt['number'])) / (member['allocation_id']+'.json')
    hc_token = None

    def release():
        # Only where the native create was never invoked: a member left 'creating' blocks the whole group.
        if hc_token:
            void_start_intent(root, task, attempt, member, 'before_native_call')
        group['members'].remove(member)
        release_unstarted_member(member)
        if hasattr(args, '_pending_allocation'):
            args._pending_allocation = None
        if hasattr(args, '_pending_start'):
            args._pending_start = None
        save_task(root, task)
        save_registry(root, registry)

    try:
        save_task(root, task)
        save_registry(root, registry)
        if task.get('quota_policy') == 'auto-v1' and isinstance(backend, Hc) and not helper:
            recheck_dispatch(root, task, attempt, args)
            hc_token = secrets.token_hex(32)
            ticks = procid.boot_clock()
            hc_intent_record(root, task, attempt, member, hc_token, ticks, datetime.now(timezone.utc).isoformat())
            tasks.advance_selection(root, task, pending_allocation=member['allocation_id'], pending_start=hc_token)
            args._pending_start = hc_token
            save_task(root, task)
            save_registry(root, registry)
    except Exception:
        # Any failure here precedes the native create, so the member is released rather than left 'creating'.
        release()
        raise
    try:
        response = backend.create_member(group, member, allocation_cwd, recipe)
        creation = ({'schema': 'hc-creation-v1', 'intent_sha256': member['hc_start_intent']['sha256'],
                     'native_response': response} if hc_token else response)
        member['creation_receipt'], member['creation_sha256'] = receipt(path, creation)
        member.update(created_identity(backend,response,member))
        member['state'] = 'started'
        record.update(creation_receipt=member['creation_receipt']) if helper else None
        if isinstance(backend, Hc):
            record.update(pane=member['pane'], terminal_id=member['terminal_id'], watch_required=True)
        save_task(root, task)
        save_registry(root, registry)
        if hc_token:
            proven = verify_pending_hc_start(root, task, attempt)
            record_hc_process_proof(root, task, attempt, proven)
            save_task(root, task)
            save_registry(root, registry)
            tasks.advance_selection(root, task, pending_allocation=member['allocation_id'], pending_start=hc_token)
            save_task(root, task)
        member['publication_receipt'] = publish_created(root,registry,group,member,backend)
        validate_record(root, backend, member)
        readback = backend.inventory()
        if isinstance(backend, Hc):
            require_visible(readback['document'], group, member)
        item = backend.locate(member, readback)
        if item is None or item.get('workspace_id') != member['workspace_id'] or item.get('tab_id') != member['tab_id']:
            raise ValueError('allocation native location readback differs')
        if task.get('quota_policy') == 'auto-v1' and isinstance(backend, Herdr):
            member['unused_shell'] = capture_unused_shell(backend, member)
        member['state'] = 'ready'
        if hc_token:
            identity = task['quota_selection']['context']['plans'][attempt['kind']]
            launcher = None
            if attempt['kind'] == 'codex':
                installed = (attempt.get('launch_plan') or {}).get('installed_codex')
                if not isinstance(installed, dict) or inspect_installed_codex(Path.home()) != installed:
                    raise ValueError('Codex launcher installation changed before hc process verification')
                launcher = installed['launcher']
            process = attest_live_process(identity['native_executable'], identity['native_executable_stat'],
                                         recipe['argv'], lambda: hc_worker_foreground(backend, member), launcher=launcher,
                                         search_path=(recipe.get('env_set') or {}).get('PATH'), cwd=recipe.get('cwd'))
            if int(process['start_identity']) <= ticks:
                raise ValueError('hc native process predates its start intent')
            if process != proven:
                raise ValueError('hc native process changed during publication')
            start_doc = {'schema': 'hc-native-start-v1', 'task': task['id'], 'attempt': attempt['number'],
                         'nonce': attempt['nonce'], 'allocation_id': member['allocation_id'],
                         'terminal_id': member['terminal_id'], 'created_ms': member['created_ms'],
                         'intent_sha256': member['hc_start_intent']['sha256'], 'creation_sha256': member['creation_sha256'],
                         'recipe_sha256': member['launch_binding']['recipe_sha256'],
                         'selection_source_sha256': attempt['native_start']['selection_source_sha256'],
                         'native_executable': identity['native_executable'],
                         'native_executable_stat': identity['native_executable_stat'], 'process': process}
            start_path = path.with_suffix('.start.json')
            start_receipt, start_sha = receipt(start_path, start_doc)
            task['lineage']['index_head'] = tasks.append_lineage_index(root, task['origin'],
                {'kind': 'start', 'task_id': task['id'], 'attempt': attempt['number'], 'nonce': attempt['nonce'],
                 'allocation_id': member['allocation_id'], 'start_receipt_sha256': start_sha},
                expected_head=task['lineage']['index_head'])
            attempt['native_start'].update(state='started', receipt=start_receipt, receipt_sha256=start_sha)
            attempt['native_started'] = True
            attempt['binding_state'] = 'native_started'
            save_task(root, task)
            save_registry(root, registry)
            args._pending_allocation = None
            args._pending_start = None
            tasks.advance_selection(root, task)
        if task.get('quota_policy') == 'auto-v1' and isinstance(backend, Herdr) and not helper:
            task['lineage']['index_head'] = tasks.append_lineage_index(root, task['origin'],
                {'kind': 'allocated_shell', 'task_id': task['id'], 'attempt': attempt['number'],
                 'nonce': attempt['nonce'], 'allocation_id': member['allocation_id'],
                 'proof_sha256': hashlib.sha256(compact(member['unused_shell']).encode()).hexdigest()},
                expected_head=task['lineage']['index_head'])
            tasks.advance_selection(root, task)
            args._pending_allocation = None
        if helper:
            record.update(pane=member['pane'], terminal_id=member['terminal_id'])
        save_task(root, task)
        save_registry(root, registry)
        return dict(placement=member, helper=record if helper else None, already_open=False,
                    process_created=isinstance(backend, Hc), env_unset=(recipe or {}).get('env_unset', []))
    except (ValueError, OSError, KeyError, TypeError, subprocess.SubprocessError) as error:
        if (isinstance(error, NativeRejected) and error.pre_dispatch
                and 'creation_receipt' not in member):
            release()
            raise
        if hc_token and (attempt.get('native_start') or {}).get('state') != 'started':
            attempt['start_unknown'] = True
            attempt['native_start']['state'] = 'unknown'
            task.pop('quota_selection', None)
            task['lineage']['index_head'] = tasks.append_lineage_index(root, task['origin'],
                {'kind': 'ambiguous_start', 'task_id': task['id'], 'attempt': attempt['number'],
                 'nonce': attempt['nonce'], 'allocation_id': member['allocation_id']},
                expected_head=task['lineage']['index_head'])
        if hasattr(args, '_pending_allocation'):
            args._pending_allocation = None
        if hasattr(args, '_pending_start'):
            args._pending_start = None
        record['watch_required'] = bool(member.get('pane') and isinstance(backend, Hc))
        save_task(root, task)
        save_registry(root, registry)
        raise


def containers(root, args):
    """Read-only eligibility, including positive anchor-only retained groups."""
    backend = adapter(args.owner, args)
    registry = read_registry(root)
    inventory = backend.inventory()
    candidates, refused = [], []
    for key, group in registry['groups'].items():
        if group['target'] != backend.target or group['creator_owner'] != args.owner:
            continue
        try:
            if key != group_key(group['creator_owner'], group['target']):
                raise ValueError('foreign full key')
            validate_record(root, backend, group['anchor'])
            check_receipt(group)
            if group['state'] not in {'ready', 'retained'}:
                raise ValueError('group is missing/displaced/ambiguous')
            if group['workspace_id'] in controller_spaces(root, backend, inventory):
                raise ValueError('controller')
            space = inventory['spaces'].get(group['workspace_id'])
            if space is None:
                raise ValueError('missing group')
            items = space['panes']
            for item in items:
                if (item.get('agent') or item.get('reported') or item.get('status') is not None):
                    raise ValueError('live_agent')
            anchor = backend.locate(group['anchor'], inventory)
            if anchor is None:
                raise ValueError('missing anchor')
            backend.anchor_ok(group['anchor'], anchor, check_agent=False)
            if (len(items) != 1 or len(space['tabs']) != 1
                    or items[0].get('terminal_id') != group['anchor']['terminal_id']):
                raise ValueError('foreign/unreceipted/live non-anchor occupant')
            if isinstance(backend, Hc):
                owned_tab(space['tabs'][0])
                hidden = [t for t in inventory['terminals'].values()
                    if t.get('state') == 'live' and t.get('labels', {}).get('herdr.space') == group['workspace_id']
                    and t.get('address') != group['anchor']['pane']]
                if hidden:
                    raise ValueError('foreign/unreceipted terminal outside document')
            for member in group['members']:
                validate_record(root,backend,member)
                native_members=inventory['terminals'].values() if isinstance(backend,Hc) else inventory['panes'].values()
                if any(item.get('terminal_id',item.get('address'))==member['terminal_id']
                       and item.get('state')!='finished' for item in native_members):
                    raise ValueError('live/unretired member remains outside or inside group')
                if member.get('state')!='retired':
                    ledger_reconciled(root,member)
            candidates.append(dict(group_key=key, workspace_id=group['workspace_id'],
                generation=group['generation'], retained='conditional_container_close_unavailable'))
        except (ValueError, KeyError, TypeError) as error:
            refused.append(dict(group_key=key, reason=str(error)))
    return dict(candidates=candidates, refused=refused, read_only=True,
                retained='conditional_container_close_unavailable')


def validate_binding(root, task, record, pane, terminal_id, kind=None, name=None, backend=None):
    from types import SimpleNamespace
    member = record['placement']
    if (member.get('task_id')!=task['id'] or member.get('attempt')!=task['attempts'][-1]['number']
            or member.get('role')!=('helper' if kind is not None else 'worker')):
        raise ValueError('binding is not this task/attempt returned worker/helper allocation')
    target = member['target']
    args = SimpleNamespace(hc_session=target['session'] if target['route'] == 'hc' else None,
                           herdr_session=target['session'] if target['route'] == 'herdr1' else None,
                           machine=target['machine_id'])
    backend = adapter(task['owner'], args) if backend is None else backend
    if backend.target != target or pane != member.get('pane') or terminal_id != member.get('terminal_id'):
        raise ValueError('binding differs from allocation receipt/target')
    validate_record(root, backend, member)
    group = history_group(read_registry(root), member['group_key'], member['generation'])
    matches=[item for item in group['members'] if item.get('allocation_id')==member['allocation_id']]
    if len(matches)!=1 or any(matches[0].get(key)!=member.get(key) for key in
            ('task_id','attempt','role','creation_receipt','creation_sha256','native_receipt','native_sha256')):
        raise ValueError('binding has no matching returned allocation receipt')
    inventory = backend.inventory()
    if member['workspace_id'] in controller_spaces(root, backend, inventory):
        raise ValueError('cannot bind a controller space')
    item = backend.locate(member, inventory)
    if item is None or relocated(backend, member, item):
        raise ValueError('allocation moved or disappeared; never rebind')
    if group['state'] != 'ready':
        raise ValueError('allocation group is ' + group['state'] + '; reconcile or restore the group first')
    if kind and kind != 'shell':
        if isinstance(backend, Herdr):
            agent = backend.call('agent', 'get', member.get('native_pane', pane))['result']['agent']
            if agent.get('agent') != kind or agent.get('name') != name or agent.get('terminal_id') != terminal_id:
                raise ValueError('helper live kind/name/terminal differs')
        elif item.get('name') != name or member['kind'] != kind:
            raise ValueError('hc helper live name/kind differs')


def verify_allocated_shell(root, task, attempt, pane, terminal_id):
    from types import SimpleNamespace
    member = attempt.get('placement') or {}
    target = member.get('target') or {}
    if target.get('route') != 'herdr1' or target.get('machine_id'):
        raise ValueError('unused shell binding requires local Herdr1 placement')
    args = SimpleNamespace(hc_session=None, herdr_session=target.get('session'), machine=None)
    backend = adapter(task['owner'], args)
    validate_binding(root, task, attempt, pane, terminal_id, backend=backend)
    current = capture_unused_shell(backend, member)
    if current != member.get('unused_shell'):
        raise ValueError('allocated shell identity differs from its receipt')
    return current


def native_worker_foreground(backend, member):
    pane = member['native_pane']
    agent = backend.call('agent', 'get', pane)['result']['agent']
    if (agent.get('agent') != member.get('kind') or agent.get('name') != member.get('agent_name')
            or agent.get('terminal_id') != member.get('terminal_id')):
        raise ValueError('native worker agent identity changed')
    process = backend.call('pane', 'process-info', '--pane', pane)['result']['process_info']
    lead = primary_foreground_process(process)
    if lead is None:
        raise ValueError('native worker foreground is ambiguous')
    return {'pid': lead.get('pid'), 'argv': lead.get('argv')}


def read_started_receipt(root, task, attempt):
    """Validate the immutable start receipt and ordered lineage entries."""
    import tasks
    member, start = attempt.get('placement') or {}, attempt.get('native_start') or {}
    target = member.get('target') or {}
    if (target.get('route') != 'herdr1' or target.get('machine_id') or start.get('state') != 'started'
            or attempt.get('native_started') is not True or attempt.get('start_unknown')
            or type(start.get('intent_boot_ticks')) is not int or start['intent_boot_ticks'] <= 0
            or not re.fullmatch(r'[a-f0-9]{64}', str(start.get('intent_token_sha256') or ''))):
        raise ValueError('native start is not a verified local Herdr worker')
    try:
        intent_at = datetime.fromisoformat(start['intent_at'])
    except (KeyError, TypeError, ValueError) as error:
        raise ValueError('native start intent time is invalid') from error
    if intent_at.tzinfo is None:
        raise ValueError('native start intent time lacks timezone')
    path = Path(start.get('receipt') or '')
    expected_path = Path(root) / task['id'] / ('placement-' + str(attempt['number'])) / (member['allocation_id'] + '.start.json')
    if path != expected_path:
        raise ValueError('native start receipt belongs to another allocation')
    raw = read_bytes(path, limit=1024 * 1024)
    digest = hashlib.sha256(raw).hexdigest()
    if digest != start.get('receipt_sha256'):
        raise ValueError('native start receipt changed')
    document = json.loads(raw)
    binding = member.get('launch_binding') or {}
    selection_hash = start.get('selection_source_sha256')
    if not re.fullmatch(r'[a-f0-9]{64}', str(selection_hash or '')):
        raise ValueError('native start selection source is invalid')
    wanted = {'schema': 'native-start-v1', 'task': task['id'], 'attempt': attempt['number'],
              'nonce': attempt['nonce'], 'allocation_id': member['allocation_id'],
              'intent_token_sha256': start.get('intent_token_sha256'),
              'intent_boot_ticks': start.get('intent_boot_ticks'),
              'intent_at': start.get('intent_at'),
              'selection_source_sha256': selection_hash,
              'recipe_sha256': binding.get('recipe_sha256'),
              'shell_proof_sha256': hashlib.sha256(compact(member.get('unused_shell')).encode()).hexdigest()}
    if any(document.get(key) != value for key, value in wanted.items()):
        raise ValueError('native start receipt scope changed')
    events = tasks.read_lineage_index(root, task['origin'])['entries']
    intents = [item for item in events if item.get('kind') == 'start_intent'
               and item.get('task_id') == task['id'] and item.get('attempt') == attempt['number']
               and item.get('nonce') == attempt['nonce'] and item.get('allocation_id') == member['allocation_id']
               and item.get('intent_token_sha256') == start.get('intent_token_sha256')
               and item.get('intent_boot_ticks') == start.get('intent_boot_ticks')
               and item.get('intent_at') == start.get('intent_at')
               and item.get('selection_source_sha256') == wanted['selection_source_sha256']
               and item.get('recipe_sha256') == wanted['recipe_sha256']
               and item.get('shell_proof_sha256') == wanted['shell_proof_sha256']]
    starts = [item for item in events if item.get('kind') == 'start' and item.get('task_id') == task['id']
              and item.get('attempt') == attempt['number'] and item.get('nonce') == attempt['nonce']
              and item.get('allocation_id') == member['allocation_id'] and item.get('start_receipt_sha256') == digest]
    if len(intents) != 1 or len(starts) != 1 or events.index(intents[0]) >= events.index(starts[0]):
        raise ValueError('native start has no ordered intent and start journal')
    return document


def read_hc_started_receipt(root, task, attempt):
    import tasks
    member, start = attempt.get('placement') or {}, attempt.get('native_start') or {}
    if ((member.get('target') or {}).get('route') != 'hc' or start.get('state') != 'started'
            or attempt.get('native_started') is not True or attempt.get('start_unknown')):
        raise ValueError('hc native start is not verified')
    reference = member.get('hc_start_intent') or {}
    intent_path = Path(reference.get('path') or '')
    expected_dir = Path(root) / task['id'] / ('placement-' + str(attempt['number']))
    if intent_path != expected_dir / (member['allocation_id'] + '.intent.json'):
        raise ValueError('hc intent belongs to another allocation')
    intent_raw = read_bytes(intent_path)
    if hashlib.sha256(intent_raw).hexdigest() != reference.get('sha256'):
        raise ValueError('hc start intent changed')
    intent = json.loads(intent_raw)
    expected = {'schema': 'hc-start-intent-v1', 'task': task['id'], 'attempt': attempt['number'],
                'nonce': attempt['nonce'], 'owner': member['creator_owner'], 'owner_epoch': attempt['owner_epoch'],
                'allocation_id': member['allocation_id'], 'target': member['target'], 'labels': member['labels'],
                'recipe_sha256': (member.get('launch_binding') or {}).get('recipe_sha256'),
                'selection_source_sha256': start.get('selection_source_sha256'),
                'intent_token_sha256': start.get('intent_token_sha256'), 'intent_boot_ticks': start.get('intent_boot_ticks'),
                'intent_at': start.get('intent_at')}
    if any(intent.get(key) != value for key, value in expected.items()) or start.get('intent_receipt_sha256') != reference['sha256']:
        raise ValueError('hc start intent scope changed')
    check_receipt(member)
    path = Path(start.get('receipt') or '')
    if path != expected_dir / (member['allocation_id'] + '.start.json'):
        raise ValueError('hc start receipt belongs to another allocation')
    raw = read_bytes(path)
    if hashlib.sha256(raw).hexdigest() != start.get('receipt_sha256'):
        raise ValueError('hc start receipt changed')
    document = json.loads(raw)
    wanted = {'schema': 'hc-native-start-v1', 'task': task['id'], 'attempt': attempt['number'],
              'nonce': attempt['nonce'], 'allocation_id': member['allocation_id'],
              'terminal_id': member.get('terminal_id'), 'created_ms': member.get('created_ms'),
              'intent_sha256': reference['sha256'], 'creation_sha256': member.get('creation_sha256'),
              'recipe_sha256': expected['recipe_sha256'], 'selection_source_sha256': expected['selection_source_sha256'],
              'native_executable': intent.get('native_executable'), 'native_executable_stat': intent.get('native_executable_stat')}
    if any(document.get(key) != value for key, value in wanted.items()):
        raise ValueError('hc start receipt does not bind its intent and creation')
    entries = tasks.read_lineage_index(root, task['origin'])['entries']
    allocations = [entry for entry in entries if entry.get('kind') == 'allocation_intent'
                   and entry.get('task_id') == task['id'] and entry.get('attempt') == attempt['number']
                   and entry.get('nonce') == attempt['nonce'] and entry.get('allocation_id') == member['allocation_id']]
    intents = [entry for entry in entries if entry.get('kind') == 'start_intent'
               and entry.get('task_id') == task['id'] and entry.get('attempt') == attempt['number']
               and entry.get('nonce') == attempt['nonce'] and entry.get('allocation_id') == member['allocation_id']
               and entry.get('intent_token_sha256') == start.get('intent_token_sha256')
               and entry.get('intent_boot_ticks') == start.get('intent_boot_ticks')
               and entry.get('intent_receipt_sha256') == reference['sha256']
               and entry.get('allocation_sha256') == intent.get('allocation_sha256')]
    starts = [entry for entry in entries if entry.get('kind') == 'start'
              and entry.get('task_id') == task['id'] and entry.get('attempt') == attempt['number']
              and entry.get('allocation_id') == member['allocation_id'] and entry.get('start_receipt_sha256') == start['receipt_sha256']]
    if (len(allocations) != 1 or len(intents) != 1 or len(starts) != 1
            or hashlib.sha256(compact(allocations[0]).encode()).hexdigest() != intent.get('allocation_sha256')
            or not entries.index(allocations[0]) < entries.index(intents[0]) < entries.index(starts[0])):
        raise ValueError('hc start has no ordered allocation, intent and start journal')
    return document


def verify_started_receipt(root, task, attempt):
    """Check a recorded native start for its verified controller; the worker may have ended or moved."""
    caller_proof(task['owner'])
    if ((attempt.get('placement') or {}).get('target') or {}).get('route') == 'hc':
        read_hc_started_receipt(root, task, attempt)
    else:
        read_started_receipt(root, task, attempt)
    return True


def verify_hc_started_attempt(root, task, attempt):
    from types import SimpleNamespace
    document = read_hc_started_receipt(root, task, attempt)
    current_selection_hash = ((task.get('quota_selection') or {}).get('source') or {}).get('sha256')
    if current_selection_hash is not None and current_selection_hash != (attempt.get('native_start') or {}).get('selection_source_sha256'):
        raise ValueError('live hc native start selection source changed')
    member = attempt['placement']
    target, binding = member['target'], member['launch_binding']
    args = SimpleNamespace(hc_session=target['session'], herdr_session=None, machine=None,
                           launch_file=Path(binding['path']))
    backend = adapter(task['owner'], args)
    validate_binding(root, task, attempt, member['pane'], member['terminal_id'], backend=backend)
    launch = launch_recipe(root, task, attempt, args, started=True)
    if (hashlib.sha256(read_bytes(args.launch_file, limit=1024 * 1024)).hexdigest() != binding.get('sha256')
            or hashlib.sha256(compact(launch).encode()).hexdigest() != binding.get('recipe_sha256')):
        raise ValueError('hc start launch binding changed')
    identity = started_native_identity(task, attempt)
    search_path = (launch.get('env_set') or {}).get('PATH')
    if (document.get('native_executable') != identity.get('native_executable')
            or document.get('native_executable_stat') != identity.get('native_executable_stat')):
        # A selection registered after a native update names the binary the recipe program
        # resolves to now; the started worker keeps the one its start receipt proved.
        if (not identity or not identity.get('native_executable')
                or identity.get('native_executable') != resolve_program_path(launch['argv'][0], search_path=search_path,
                                                                            cwd=launch.get('cwd'))):
            raise ValueError('hc native executable identity changed')
    launcher = None
    if attempt['kind'] == 'codex':
        installed = (attempt.get('launch_plan') or {}).get('installed_codex')
        if not isinstance(installed, dict) or inspect_installed_codex(Path.home()) != installed:
            raise ValueError('Codex launcher installation changed since reservation')
        launcher = installed['launcher']
    proof = attest_live_process(document.get('native_executable'), document.get('native_executable_stat'),
                               launch['argv'], lambda: hc_worker_foreground(backend, member), launcher=launcher,
                               search_path=search_path, cwd=launch.get('cwd'), frozen_start=True)
    if proof != document.get('process') or int(proof['start_identity']) <= attempt['native_start']['intent_boot_ticks']:
        raise ValueError('hc foreground process identity or start ordering changed')
    return True


def policy_original_prompt(task, attempt):
    original = attempt.get('original_launch_request')
    if attempt.get('reuse'):
        original = next((item.get('original_launch_request') for item in task.get('attempts', [])
                         if item is not attempt and item.get('kind') == attempt.get('kind')
                         and item.get('agent') == attempt.get('agent') and item.get('original_launch_request')), None)
    if not isinstance(original, dict) or not isinstance(original.get('prompt'), str) or not original['prompt']:
        raise ValueError('native session has no frozen original prompt')
    return original['prompt']


def policy_session_identity(root, task, attempt, deadline):
    import quota
    plan = attempt.get('launch_plan') or {}
    cwd = (attempt.get('execution_context') or {}).get('execution_cwd')
    start = (attempt.get('native_start') or {}).get('intent_at')
    prompt = policy_original_prompt(task, attempt)
    if attempt.get('kind') == 'claude':
        session = plan.get('native_session_id')
        if attempt.get('reuse') and attempt.get('resume_session') != session:
            raise ValueError('Claude resumed session differs from frozen plan')
        identity = quota.claude_session_identity(plan.get('claude_config_home') or '', cwd, session,
                                                  prompt, start, resume=bool(attempt.get('reuse')))
        identity['evidence_class'] = 'native session UUID in frozen launch argv'
        return identity
    if attempt.get('kind') == 'codex' and not attempt.get('reuse'):
        return quota.codex_session_identity(plan.get('codex_home') or '', cwd, prompt,
                                             attempt.get('nonce'), start, deadline)
    if attempt.get('kind') == 'codex' and attempt.get('reuse'):
        prior = [item for item in task.get('attempts', []) if item.get('number', 0) < attempt['number']
                 and item.get('kind') == 'codex' and item.get('agent') == attempt.get('agent')
                 and item.get('observed_session') == attempt.get('resume_session')]
        if not prior:
            raise ValueError('Codex resume requires an earlier observed native binding')
        previous = prior[-1]
        binding = previous.get('native_binding')
        if not isinstance(binding, dict) or verify_policy_binding(root, task, previous, binding) is not True:
            raise ValueError('Codex resume requires an earlier verified native binding')
        return quota.codex_resume_identity(binding, cwd, prompt,
            (attempt.get('turn_launch_request') or {}).get('prompt'), attempt.get('nonce'), start)
    raise ValueError('native policy session discovery is unavailable for this attempt')


def verify_policy_binding(root, task, attempt, binding):
    import quota
    if not isinstance(binding, dict):
        raise ValueError('native policy binding is missing')
    directory = Path(root) / task['id'] / ('placement-' + str(attempt['number']))
    reference = Path(binding.get('receipt') or '')
    if reference != directory / 'policy-binding.json':
        raise ValueError('native policy binding receipt belongs to another attempt')
    raw = read_bytes(reference, limit=1024 * 1024)
    if hashlib.sha256(raw).hexdigest() != binding.get('receipt_sha256'):
        raise ValueError('native policy binding receipt changed')
    document = json.loads(raw)
    expected = {'schema': 'native-policy-binding-v1', 'task': task['id'], 'attempt': attempt['number'],
                'nonce': attempt.get('nonce'), 'host': socket.gethostname(), 'harness': attempt.get('kind'),
                'cwd': (attempt.get('execution_context') or {}).get('execution_cwd'),
                'started_at': (attempt.get('native_start') or {}).get('intent_at'),
                'start_receipt_sha256': (attempt.get('native_start') or {}).get('receipt_sha256')}
    if any(document.get(key) != value or binding.get(key) != value for key, value in expected.items()):
        raise ValueError('native policy binding scope changed')
    if {key: value for key, value in binding.items() if key not in {'receipt', 'receipt_sha256'}} != document:
        raise ValueError('native policy binding differs from its receipt')
    member = attempt.get('placement') or {}
    if (member.get('target') or {}).get('route') == 'hc':
        read_hc_started_receipt(root, task, attempt)
    else:
        read_started_receipt(root, task, attempt)
    identity = policy_session_identity(root, task, attempt, document['deadline'])
    for key in ('path', 'native_root', 'session', 'cwd', 'device', 'inode', 'started_at', 'evidence_class'):
        if identity.get(key) != document.get(key):
            raise ValueError('native policy transcript identity changed')
    fd = quota._open_native_stream(document['path'])
    try:
        stat_result = os.fstat(fd)
        remaining = document['size']
        if type(remaining) is not int or remaining < 0 or stat_result.st_size < remaining:
            raise ValueError('native policy transcript was truncated')
        digest = hashlib.sha256()
        while remaining:
            chunk = os.read(fd, min(remaining, 1024 * 1024))
            if not chunk:
                raise ValueError('native policy transcript was truncated')
            digest.update(chunk)
            remaining -= len(chunk)
        if digest.hexdigest() != document.get('sha256'):
            raise ValueError('native policy transcript prefix changed')
    finally:
        os.close(fd)
    return True


def register_policy_binding(root, task, attempt, asserted_path):
    if verify_started_attempt(root, task, attempt) is not True:
        raise ValueError('native worker process is not verified')
    existing = attempt.get('native_binding')
    if existing:
        verify_policy_binding(root, task, attempt, existing)
        if str(asserted_path) != existing['path']:
            raise ValueError('transcript is only an assertion on the registered source')
        return existing
    deadline = datetime.now(timezone.utc).isoformat()
    identity = policy_session_identity(root, task, attempt, deadline)
    if str(asserted_path) != identity['path']:
        raise ValueError('transcript is only an assertion on the derived source')
    if verify_started_attempt(root, task, attempt) is not True:
        raise ValueError('native worker process changed during session discovery')
    document = {**identity, 'schema': 'native-policy-binding-v1', 'task': task['id'],
                'attempt': attempt['number'], 'nonce': attempt['nonce'], 'host': socket.gethostname(),
                'harness': attempt['kind'], 'deadline': deadline,
                'start_receipt_sha256': attempt['native_start']['receipt_sha256']}
    destination = Path(root) / task['id'] / ('placement-' + str(attempt['number'])) / 'policy-binding.json'
    path, digest = receipt(destination, document)
    binding = {**document, 'receipt': path, 'receipt_sha256': digest}
    attempt['native_binding'] = binding
    return binding


def verify_started_attempt(root, task, attempt):
    """Recheck a journaled Herdr native start against live process and receipt."""
    from types import SimpleNamespace
    if ((attempt.get('placement') or {}).get('target') or {}).get('route') == 'hc':
        return verify_hc_started_attempt(root, task, attempt)
    procid.require_linux('the herdr1 managed start proof')
    document = read_started_receipt(root, task, attempt)
    member, start = attempt['placement'], attempt['native_start']
    target, binding = member['target'], member['launch_binding']
    selection = task.get('quota_selection') or {}
    current_selection_hash = (selection.get('source') or {}).get('sha256')
    if current_selection_hash is not None and current_selection_hash != start.get('selection_source_sha256'):
        raise ValueError('live native start selection source changed')
    args = SimpleNamespace(hc_session=None, herdr_session=target['session'], machine=None,
                           launch_file=Path(binding.get('path') or ''))
    backend = adapter(task['owner'], args)
    validate_binding(root, task, attempt, member['pane'], member['terminal_id'], backend=backend)
    launch = launch_recipe(root, task, attempt, args, started=True)
    if (hashlib.sha256(read_bytes(args.launch_file, limit=1024 * 1024)).hexdigest() != binding.get('sha256')
            or hashlib.sha256(compact(launch).encode()).hexdigest() != binding.get('recipe_sha256')):
        raise ValueError('native start launch binding changed')
    identity = started_native_identity(task, attempt)
    launcher = None
    if attempt['kind'] == 'codex':
        installed = (attempt.get('launch_plan') or {}).get('installed_codex')
        if not isinstance(installed, dict) or inspect_installed_codex(Path.home()) != installed:
            raise ValueError('Codex launcher installation changed since reservation')
        launcher = installed['launcher']
    proof = attest_live_process(identity.get('native_executable'), identity.get('native_executable_stat'),
                               launch['argv'], lambda: native_worker_foreground(backend, member), launcher=launcher,
                               search_path=(launch.get('env_set') or {}).get('PATH'), cwd=launch.get('cwd'))
    if proof != document.get('process') or int(proof['start_identity']) <= int(start.get('intent_boot_ticks') or 0):
        raise ValueError('native process identity or start ordering changed')
    return True


def verify_agy_started(root, task, attempt):
    if attempt.get('kind') != 'agy' or verify_started_attempt(root, task, attempt) is not True:
        raise ValueError('agy native start is not verified')
    start = attempt['native_start']
    document = json.loads(read_bytes(start['receipt'], limit=1024 * 1024))
    return {'receipt_sha256': start['receipt_sha256'], 'process': document['process']}


def process_group_is_empty(group, session, allowed_pids=()):
    """Scan the worker's group/session, with a positive control (Linux /proc, macOS procid)."""
    if type(group) is not int or group <= 0 or type(session) is not int or session <= 0:
        raise ValueError('native process group identity is invalid')
    if procid.darwin():
        return procid.group_is_empty(group, session, allowed_pids)
    seen_self = False
    occupied = []
    for name in os.listdir('/proc'):
        if not name.isdigit():
            continue
        try:
            data = (Path('/proc') / name / 'stat').read_text().rsplit(') ', 1)
        except (FileNotFoundError, ProcessLookupError):
            # Exited before open (ENOENT) or between open and read (ESRCH).
            continue
        except OSError as error:
            raise ValueError('native process group inventory is incomplete') from error
        if len(data) != 2 or len(data[1].split()) <= 19:
            raise ValueError('native process group inventory is malformed')
        fields = data[1].split()
        if int(name) == os.getpid():
            seen_self = True
        if (fields[2] == str(group) or fields[3] == str(session)) and int(name) not in allowed_pids:
            occupied.append(int(name))
    if not seen_self:
        raise ValueError('native process group inventory failed its positive control')
    return not occupied


def attributed_process_scan(task_directory, nonce, worker_pid, worker_start):
    """Inventory readable processes and attribute only observable matches (Linux /proc, macOS procid)."""
    directory = str(task_directory)
    if (not Path(directory).is_absolute() or not isinstance(nonce, str) or not nonce
            or type(worker_pid) is not int or worker_pid <= 0 or not str(worker_start).isdigit()):
        raise ValueError('attribution scan identity is invalid')
    if procid.darwin():
        processes, counts = procid.attribution_inventory(worker_pid)
        return attribute_processes(directory, nonce, worker_pid, worker_start, processes, counts)
    counts = {'seen': 0, 'stat_readable': 0, 'cmdline_readable': 0, 'unreadable': 0, 'vanished': 0}
    processes = {}
    for name in os.listdir('/proc'):
        if not name.isdigit():
            continue
        counts['seen'] += 1
        try:
            raw = (Path('/proc') / name / 'stat').read_text().rsplit(') ', 1)
            if len(raw) != 2 or len(raw[1].split()) <= 19:
                raise ValueError('malformed stat')
            fields = raw[1].split()
            parent, start = int(fields[1]), fields[19]
            counts['stat_readable'] += 1
        except (FileNotFoundError, ProcessLookupError):
            counts['vanished'] += 1
            continue
        except (PermissionError, ValueError, OSError):
            counts['unreadable'] += 1
            continue
        try:
            command = (Path('/proc') / name / 'cmdline').read_bytes()
            counts['cmdline_readable'] += 1
        except (FileNotFoundError, ProcessLookupError):
            counts['vanished'] += 1
            continue
        except (PermissionError, OSError):
            counts['unreadable'] += 1
            command = b''
        processes[int(name)] = {'parent': parent, 'start': start, 'state': fields[0], 'cmdline': command}
    return attribute_processes(directory, nonce, worker_pid, worker_start, processes, counts)


def attribute_processes(directory, nonce, worker_pid, worker_start, processes, counts):
    """Attribute live processes naming the task directory or nonce, or descending from the worker."""
    if os.getpid() not in processes:
        raise ValueError('attribution scan failed its positive control')
    worker = processes.get(worker_pid)
    worker_valid = bool(worker and worker['start'] == str(worker_start))
    attributed = []
    for pid, process in processes.items():
        if process['state'] in {'Z', 'X'}:
            continue
        command = process['cmdline']
        matched = directory.encode() in command or nonce.encode() in command
        parent, visited = process['parent'], set()
        while not matched and worker_valid and parent in processes and parent not in visited:
            if parent == worker_pid:
                matched = True
                break
            visited.add(parent)
            parent = processes[parent]['parent']
        if matched:
            attributed.append(pid)
    return {'evidence_class': SETTLEMENT_EVIDENCE_CLASS, 'attributed_live_pids': sorted(attributed), 'counts': counts}


def same_stopped_proof(first, second):
    if not isinstance(first, dict) or not isinstance(second, dict):
        return False
    for value in (first, second):
        scan = value.get('attribution_scan') or {}
        counts = scan.get('counts')
        if (scan.get('evidence_class') != SETTLEMENT_EVIDENCE_CLASS or scan.get('attributed_live_pids') != []
                or not isinstance(counts, dict)
                or set(counts) != {'seen', 'stat_readable', 'cmdline_readable', 'unreadable', 'vanished'}
                or any(type(value) is not int or value < 0 for value in counts.values())
                or counts['seen'] < 1 or counts['stat_readable'] < 1 or counts['cmdline_readable'] < 1):
            return False
    return {k: v for k, v in first.items() if k != 'attribution_scan'} == {
        k: v for k, v in second.items() if k != 'attribution_scan'}


def verify_stopped_attempt(root, task, attempt):
    """Check a started worker's receipt, current shell and empty process group."""
    from types import SimpleNamespace
    if ((attempt.get('placement') or {}).get('target') or {}).get('route') == 'hc':
        return verify_hc_stopped_attempt(root, task, attempt)
    procid.require_linux('the herdr1 managed start proof')
    document = read_started_receipt(root, task, attempt)
    member, process = attempt['placement'], document.get('process') or {}
    target = member['target']
    if (type(process.get('pid')) is not int or type(process.get('process_group')) is not int
            or type(process.get('session')) is not int or not str(process.get('start_identity') or '').isdigit()):
        raise ValueError('native start receipt lacks process group identity')
    args = SimpleNamespace(hc_session=None, herdr_session=target['session'], machine=None)
    backend = adapter(task['owner'], args)
    if backend.target != target:
        raise ValueError('stopped worker target changed')
    validate_record(root, backend, member)
    group = history_group(read_registry(root), member['group_key'], member['generation'])
    matching = [item for item in group['members'] if item.get('allocation_id') == member['allocation_id']]
    if len(matching) != 1 or any(matching[0].get(key) != member.get(key) for key in
            ('task_id', 'attempt', 'role', 'creation_receipt', 'creation_sha256', 'pane', 'terminal_id')):
        raise ValueError('stopped worker allocation receipt changed')
    item = backend.locate(member, backend.inventory())
    if (item is None or item.get('workspace_id') != member['workspace_id'] or item.get('tab_id') != member['tab_id']):
        raise ValueError('stopped worker allocation is absent or moved')
    shell = capture_unused_shell(backend, member)
    if shell != member.get('unused_shell') or shell['pid'] == process['pid']:
        raise ValueError('stopped worker did not return to its recorded shell')
    if not process_group_is_empty(process['process_group'], process['session'], {shell['pid']}):
        raise ValueError('worker process group still has live or unreaped processes')
    if capture_unused_shell(backend, member) != shell or not process_group_is_empty(
            process['process_group'], process['session'], {shell['pid']}):
        raise ValueError('stopped worker changed during settlement verification')
    scan = attributed_process_scan(Path(root) / task['id'], attempt['nonce'], process['pid'], process['start_identity'])
    if scan['attributed_live_pids']:
        raise ValueError('attributed worker processes remain: ' + ', '.join(map(str, scan['attributed_live_pids'])))
    return {'start_receipt_sha256': attempt['native_start']['receipt_sha256'], 'shell': shell,
            'process_group': process['process_group'], 'session': process['session'],
            'attribution_scan': scan}


def hc_worker_is_live(process):
    """Whether the receipt's worker process still runs; a zombie or a reaped process does not."""
    if procid.darwin():
        try:
            return procid.is_live(process['pid'], process['start_identity'])
        except ValueError as error:
            raise ValueError('hc worker process state is unavailable') from error
    try:
        fields = (Path('/proc') / str(process['pid']) / 'stat').read_text().rsplit(') ', 1)[1].split()
    except (FileNotFoundError, ProcessLookupError):
        fields = None
    except (OSError, IndexError) as error:
        raise ValueError('hc worker process state is unavailable') from error
    if fields is not None and len(fields) <= 19:
        raise ValueError('hc worker process state is malformed')
    return bool(fields and fields[19] == str(process['start_identity']) and fields[0] not in {'Z', 'X'})


def verify_hc_stopped_attempt(root, task, attempt):
    """Verify the receipt-bound hc terminal ended and scan its process lineage."""
    from types import SimpleNamespace
    document = read_hc_started_receipt(root, task, attempt)
    member, process = attempt['placement'], document.get('process') or {}
    if (type(process.get('pid')) is not int or type(process.get('process_group')) is not int
            or type(process.get('session')) is not int or not str(process.get('start_identity') or '').isdigit()):
        raise ValueError('hc start receipt lacks process group identity')
    target = member['target']
    args = SimpleNamespace(hc_session=target['session'], herdr_session=None, machine=None)
    backend = adapter(task['owner'], args)
    if backend.target != target:
        raise ValueError('stopped hc target changed')
    validate_record(root, backend, member)
    group = history_group(read_registry(root), member['group_key'], member['generation'])
    matching = [item for item in group['members'] if item.get('allocation_id') == member['allocation_id']]
    if len(matching) != 1 or any(matching[0].get(key) != member.get(key) for key in
            ('task_id', 'attempt', 'role', 'creation_receipt', 'creation_sha256', 'pane', 'terminal_id')):
        raise ValueError('stopped hc allocation receipt changed')
    item = backend.verify_terminal(member)
    if item.get('state') != 'finished':
        raise ValueError('hc terminal has not finished')
    inventory = backend.inventory()
    location = inventory['panes'].get(member['pane'])
    if relocated(backend, member, location or {}):
        raise ValueError('stopped hc terminal was moved')
    # A finished terminal may have no tab; its recorded tab id must not now show another terminal.
    if location is None and any(tab.get('id') == member['tab_id'] and any(
            address != member['pane'] for _, address in leaves(tab['root']))
            for space in inventory['spaces'].values() for tab in space['tabs']):
        raise ValueError('stopped hc terminal tab now holds another terminal')
    if hc_worker_is_live(process):
        raise ValueError('hc worker process is still live')
    if not process_group_is_empty(process['process_group'], process['session']):
        raise ValueError('hc worker process group still has live or unreaped processes')
    again = backend.verify_terminal(member)
    if (again.get('state') != 'finished' or again.get('created_ms') != member['created_ms']
            or not process_group_is_empty(process['process_group'], process['session'])):
        raise ValueError('stopped hc terminal changed during verification')
    scan = attributed_process_scan(Path(root) / task['id'], attempt['nonce'], process['pid'], process['start_identity'])
    if scan['attributed_live_pids']:
        raise ValueError('attributed worker processes remain: ' + ', '.join(map(str, scan['attributed_live_pids'])))
    return {'start_receipt_sha256': attempt['native_start']['receipt_sha256'], 'shell': None,
            'terminal_id': member['terminal_id'], 'created_ms': member['created_ms'],
            'process_group': process['process_group'], 'session': process['session'], 'attribution_scan': scan}


# The only evidenced native permission dialog shape: Claude Code's prompt with numbered
# Yes/No options (evals/blocked-on-dialog/files/pane-tail.txt). Codex and agy have none.
CLAUDE_PERMISSION_DIALOG = 'Do you want to proceed?'
# agy's own words when its AI credits run out (live hc status msg and screen, 2026-12-07).
AGY_CREDIT_SCREEN_TOKEN = 'your ai credits balance is too low'
LIMIT_SCREEN_TOKENS = ('usage limit', 'rate limit', 'quota exceeded', 'limit reached', AGY_CREDIT_SCREEN_TOKEN)
# agy's --log-file line for the same stop. glog prefix: E<MMDD> <HH:MM:SS.micro> <tid> <file:line>]
# in host local time. Only this exact transport error is quota evidence; other log text never is.
AGY_LOG_EXHAUSTION_TOKEN = 'resource_exhausted (code 429)'
AGY_LOG_EXHAUSTION_LINE = re.compile(
    r'E(?P<month>\d{2})(?P<day>\d{2}) (?P<clock>\d{2}:\d{2}:\d{2}\.\d{6}) +\d+ [\w.]+:\d+\] '
    r'(?:agent executor error: )?generating and executing: transport error \(ResourceExhausted, HTTP 429\): '
    r'Resource has been exhausted \(e\.g\. check quota\)\.: RESOURCE_EXHAUSTED \(code 429\)'
    r'(?:: Resource has been exhausted \(e\.g\. check quota\)\.)?')
AGY_EXHAUSTION_MATCHES = (AGY_CREDIT_SCREEN_TOKEN, AGY_LOG_EXHAUSTION_TOKEN)
# A screen that also shows a permission dialog or a sign-in prompt is never quota evidence.
NOT_QUOTA_SCREEN_TOKENS = (CLAUDE_PERMISSION_DIALOG.lower(), 'not logged in', 'not signed in', 'please log in',
                           'please sign in', 'log in to continue', 'sign in to continue', 'login required')


def interruption_screen_match(harness, text):
    """Return the recognized quota token in a stopped native screen, or None."""
    lowered = text.lower()
    if any(token in lowered for token in NOT_QUOTA_SCREEN_TOKENS):
        return None
    tokens = ('usage limit', 'rate limit', 'quota exceeded', 'limit reached')
    if harness == 'agy':
        tokens = (AGY_CREDIT_SCREEN_TOKEN,) + tokens
    return next((token for token in tokens if token in lowered), None)


def agy_log_exhaustion(root, task, attempt):
    """Return this attempt's agy log lines that record RESOURCE_EXHAUSTED after its latest start.

    agy runs in an alternate screen, so once the controller stops it the hc screen keeps only
    the resume hint and the credit message is gone; the attempt's own --log-file keeps the error.
    """
    import agy
    path = Path(root) / task['id'] / ('agy-cli-%s.log' % attempt['number'])
    try:
        raw = agy.read_regular(path, limit=16 * 1024 * 1024)
    except (OSError, ValueError):
        return None
    start = datetime.fromisoformat((attempt.get('native_start') or {}).get('intent_at', '').replace('Z', '+00:00'))
    if start.tzinfo is None:
        raise ValueError('agy log evidence requires a timezone-aware native start')
    local_start = start.astimezone()
    lines = []
    for number, line in enumerate(raw.decode('utf-8', errors='replace').splitlines(), 1):
        found = AGY_LOG_EXHAUSTION_LINE.fullmatch(line.strip())
        if not found:
            continue
        clock = datetime.strptime(found['clock'], '%H:%M:%S.%f').time()
        at = None
        for year in (local_start.year, local_start.year + 1):
            try:
                candidate = datetime.combine(datetime(year, int(found['month']), int(found['day'])).date(), clock,
                                             tzinfo=local_start.tzinfo)
            except ValueError:
                continue
            if candidate >= local_start:
                at = candidate
                break
        if at is not None and at <= datetime.now().astimezone():
            lines.append({'line': number, 'text': line.strip(), 'at': at.isoformat()})
    if not lines:
        return None
    return {'path': str(path), 'sha256': hashlib.sha256(raw).hexdigest(), 'lines': lines}


def verify_policy_screen(root, task, attempt, path, digest):
    """N12: re-read the bound live native terminal; caller text alone never creates a hold."""
    from types import SimpleNamespace
    if attempt.get('kind') != 'claude':
        raise ValueError('no evidenced native permission dialog shape for ' + str(attempt.get('kind')))
    member = attempt.get('placement') or {}
    target = member.get('target') or {}
    session = attempt.get('native_session') or attempt.get('observed_session')
    if (target.get('machine_id') or target.get('route') != 'herdr1' or not member.get('terminal_id')
            or not attempt.get('native_started') or not isinstance(session, str) or not session):
        raise ValueError('policy screen requires a started local Herdr native worker')
    if verify_started_attempt(root, task, attempt) is not True:
        raise ValueError('policy screen worker process is not verified')
    backend = adapter(task['owner'], SimpleNamespace(hc_session=None, herdr_session=target['session'], machine=None))
    if backend.target != target:
        raise ValueError('policy screen target changed')
    validate_binding(root, task, attempt, member.get('pane'), member.get('terminal_id'), backend=backend)
    live = backend.call('agent', 'read', attempt['agent'], '--source', 'recent-unwrapped', '--lines', '40', raw=True)
    raw = read_bytes(path, limit=DOC_LIMIT)
    if not isinstance(live, str) or live.encode('utf-8') != raw or hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError('policy screen differs from the bound native terminal')
    if any(token in live.lower() for token in LIMIT_SCREEN_TOKENS):
        raise ValueError('a usage or rate-limit dialog is never a policy screen')
    lines = live.splitlines()
    for index, line in enumerate(lines):
        if CLAUDE_PERMISSION_DIALOG in line:
            options = '\n'.join(lines[index + 1:index + 6])
            if re.search(r'\b1\. Yes\b', options) and re.search(r'\b\d\. No\b', options):
                return {'classification': 'policy_unclassified', 'attempt': attempt['number'],
                        'nonce': attempt['nonce'], 'host': socket.gethostname(), 'session': session,
                        'receipt_sha256': digest, 'line': index + 1}
    raise ValueError('screen shows no recognized native permission dialog')


def capture_interruption_screen(root, task, attempt):
    """Read the bound native terminal; callers cannot supply screen bytes."""
    from types import SimpleNamespace
    member = attempt.get('placement') or {}
    target = member.get('target') or {}
    if (target.get('machine_id') or target.get('route') not in {'herdr1', 'hc'}
            or not isinstance(member.get('terminal_id'), str) or not member['terminal_id']):
        raise ValueError('interruption inspection requires a local native target')
    stopped = verify_stopped_attempt(root, task, attempt)
    stopped_at = datetime.now(timezone.utc).isoformat()
    session = target.get('session')
    args = SimpleNamespace(hc_session=session if target['route'] == 'hc' else None,
                           herdr_session=session if target['route'] == 'herdr1' else None, machine=None)
    backend = adapter(task['owner'], args)
    if backend.target != target:
        raise ValueError('interruption inspection target changed')
    if target['route'] == 'hc':
        if backend.verify_terminal(member).get('state') != 'finished':
            raise ValueError('interruption inspection hc terminal is not finished')
    else:
        validate_binding(root, task, attempt, member.get('pane'), member.get('terminal_id'), backend=backend)
    if target['route'] == 'herdr1':
        raw = backend.call('agent', 'read', attempt['agent'], '--source', 'recent-unwrapped', '--lines', '40', raw=True)
    else:
        raw = native(['hc', 'read', '--json', member['terminal_id']], env=backend.env, raw=True)
    if not isinstance(raw, str):
        raise ValueError('native interruption screen is not text')
    data = raw.encode('utf-8')
    matched = interruption_screen_match(attempt.get('kind'), raw)
    log_evidence = None
    if not matched and attempt.get('kind') == 'agy' and not any(token in raw.lower() for token in NOT_QUOTA_SCREEN_TOKENS):
        log_evidence = agy_log_exhaustion(root, task, attempt)
        if log_evidence:
            matched = AGY_LOG_EXHAUSTION_TOKEN
            data += ('\n--- agy log %s (sha256 %s) ---\n' % (log_evidence['path'], log_evidence['sha256'])
                     + ''.join('%d: %s\n' % (item['line'], item['text']) for item in log_evidence['lines'])).encode()
    if not matched:
        raise ValueError('native screen has no recognized quota or limit text')
    if not same_stopped_proof(verify_stopped_attempt(root, task, attempt), stopped):
        raise ValueError('worker stop proof changed during inspection')
    observed = datetime.now(timezone.utc).isoformat()
    directory_path = Path(root) / task['id']
    path = directory_path / ('interruption-screen-' + secrets.token_hex(16) + '.txt')
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'wb') as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    record = {'schema': 'native-interruption-screen-v1', 'task': task['id'], 'attempt': attempt['number'],
              'nonce': attempt['nonce'], 'owner': task['owner'], 'owner_epoch': owner_epoch(task),
              'terminal_id': member.get('terminal_id'), 'pane': member.get('pane'), 'target': target,
              'path': str(path), 'sha256': hashlib.sha256(data).hexdigest(), 'matched': matched,
              'stopped_at': stopped_at, 'observed_at': observed, 'native_end': stopped}
    if log_evidence:
        record['agy_log'] = log_evidence
    receipt_path = path.with_suffix('.json')
    record['receipt'], record['receipt_sha256'] = receipt(receipt_path, record)
    return record


def verify_quota_interruption(root, task, attempt, evidence):
    """Verify registered post-stop native evidence against the frozen attempt."""
    if evidence.get('source') == 'fixed_rpc':
        import tasks
        if attempt.get('kind') != 'codex':
            raise ValueError('post-stop RPC requires a Codex attempt')
        if sum(item == evidence for item in task.get('quota_rpc_history', [])) != 1:
            raise ValueError('post-stop quota status is not registered')
        context = evidence.get('interruption_context') or {}
        member = attempt.get('placement') or {}
        plan = attempt.get('launch_plan') or {}
        plan_path = Path(attempt.get('plan') or '')
        if not plan_path.is_absolute() or not plan_path.is_relative_to(Path(root) / task['id']):
            raise ValueError('post-stop quota plan is foreign')
        plan_raw = read_bytes(plan_path, limit=1024 * 1024)
        if (hashlib.sha256(plan_raw).hexdigest() != evidence.get('plan_sha256')
                or json.loads(plan_raw) != plan
                or evidence.get('codex_home') != plan.get('codex_home')
                or evidence.get('native_executable') != plan.get('native_executable')
                or evidence.get('native_executable_stat') != plan.get('native_executable_stat')):
            raise ValueError('post-stop quota prepared home, plan or binary identity changed')
        expected = {'task': task['id'], 'attempt': attempt['number'], 'nonce': attempt['nonce'],
                    'terminal_id': member.get('terminal_id')}
        if (any(context.get(key) != value for key, value in expected.items())
                or not member.get('terminal_id') or evidence.get('owner_epoch') != owner_epoch(task)
                or not same_stopped_proof(verify_stopped_attempt(root, task, attempt), context.get('native_end'))):
            raise ValueError('post-stop quota status scope or stop proof changed')
        stopped = datetime.fromisoformat(context['stopped_at'].replace('Z', '+00:00'))
        observed = datetime.fromisoformat(evidence['observed_at'].replace('Z', '+00:00'))
        started = datetime.fromisoformat(attempt['native_start']['intent_at'].replace('Z', '+00:00'))
        if any(value.tzinfo is None for value in (started, stopped, observed)) or not started <= stopped <= observed:
            raise ValueError('post-stop quota status ordering changed')
        tasks.registered_codex_signal(root, task, evidence, codex_home=plan['codex_home'],
                                      executable=plan['native_executable'], at=int(observed.timestamp()))
        earlier = []
        for item in task.get('quota_rpc_history', []):
            if item.get('plan_sha256') != evidence['plan_sha256'] or item == evidence:
                continue
            try:
                at = datetime.fromisoformat(item['observed_at'].replace('Z', '+00:00'))
            except (KeyError, TypeError, ValueError):
                raise ValueError('pre-start quota account receipt has invalid time')
            if at.tzinfo is None:
                raise ValueError('pre-start quota account receipt lacks timezone')
            if at <= started:
                tasks.registered_codex_signal(root, task, item, codex_home=plan['codex_home'],
                                              executable=plan['native_executable'], at=int(at.timestamp()))
                earlier.append((at, item))
        continuity = 'not proven (no pre-start receipt); same prepared home'
        if earlier:
            prior = max(earlier, key=lambda pair: pair[0])[1]
            if prior.get('account_sha256') != evidence.get('account_sha256'):
                raise ValueError('post-stop quota account differs from pre-start receipt')
            continuity = 'matching pre-start account hash; same prepared home'
        return {'stopped': True, 'attempt': attempt['number'], 'nonce': attempt['nonce'],
                'session': attempt.get('native_session') or attempt.get('observed_session'),
                'host': __import__('socket').gethostname(), 'receipt_sha256': evidence['sha256'],
                'started_at': started.isoformat(), 'stopped_at': context['stopped_at'],
                'observed_at': evidence['observed_at'], 'account_continuity': continuity,
                'front_available': False, 'front_owner': task['owner']}
    if evidence.get('source') != 'controller_screen':
        raise ValueError('native interruption source verification is unavailable')
    matches = [item for item in task.get('interruption_inspections', [])
               if item.get('path') == evidence.get('path') and item.get('sha256') == evidence.get('sha256')]
    if len(matches) != 1:
        raise ValueError('native interruption inspection is not registered')
    record = matches[0]
    member = attempt.get('placement') or {}
    expected = {'schema': 'native-interruption-screen-v1', 'task': task['id'], 'attempt': attempt['number'],
                'nonce': attempt['nonce'], 'owner': task['owner'], 'owner_epoch': owner_epoch(task),
                'terminal_id': member.get('terminal_id'), 'pane': member.get('pane'), 'target': member.get('target')}
    if any(record.get(key) != value for key, value in expected.items()):
        raise ValueError('native interruption inspection belongs to another attempt or terminal')
    path, receipt_path = Path(record.get('path') or ''), Path(record.get('receipt') or '')
    directory_path = Path(root) / task['id']
    if path.parent != directory_path or receipt_path != path.with_suffix('.json'):
        raise ValueError('native interruption inspection path is foreign')
    raw, saved = read_bytes(path), read_bytes(receipt_path)
    if (hashlib.sha256(raw).hexdigest() != record.get('sha256')
            or hashlib.sha256(saved).hexdigest() != record.get('receipt_sha256')):
        raise ValueError('native interruption inspection digest changed')
    document = json.loads(saved)
    if document != {key: value for key, value in record.items() if key not in {'receipt', 'receipt_sha256'}}:
        raise ValueError('native interruption inspection receipt changed')
    matched = record.get('matched')
    allowed = {'usage limit', 'rate limit', 'quota exceeded', 'limit reached'}
    if attempt.get('kind') == 'agy':
        allowed |= set(AGY_EXHAUSTION_MATCHES)
    text = raw.decode('utf-8').lower()
    if (matched not in allowed or matched not in text
            or any(token in text for token in NOT_QUOTA_SCREEN_TOKENS)):
        raise ValueError('native interruption screen match changed')
    if not same_stopped_proof(verify_stopped_attempt(root, task, attempt), record.get('native_end')):
        raise ValueError('native interruption stop proof changed')
    stopped = datetime.fromisoformat(record['stopped_at'])
    observed = datetime.fromisoformat(record['observed_at'])
    if stopped.tzinfo is None or observed.tzinfo is None or stopped > observed:
        raise ValueError('native interruption inspection ordering changed')
    return {'screen_confirmed': True, 'stopped': True, 'attempt': attempt['number'], 'nonce': attempt['nonce'],
            'session': attempt.get('native_session') or attempt.get('observed_session'),
            'host': __import__('socket').gethostname(), 'receipt_sha256': record['sha256'],
            'started_at': attempt['created_at'], 'stopped_at': record['stopped_at'], 'observed_at': record['observed_at'],
            'matched': matched, 'front_available': False, 'front_owner': task['owner']}


REMOTE_HC_PANE = re.compile(r'[a-z0-9][a-z0-9_-]{0,31}/t[0-9a-z]+')


def verify_quota_successor(task, prior_task, attempt, kind):
    """Admit a harness change after a recorded quota stop of exactly this settled attempt.

    Only the owner's recorded Claude-remainder grant admits it: the episode names the
    attempt's task, number, nonce and harness, the attempt's managed settlement names the
    episode's session, and no policy hold is active. Legacy tasks never pass here.
    """
    if (kind != 'claude' or task.get('quota_policy') != 'auto-v1' or prior_task.get('quota_policy') != 'auto-v1'
            or any((item.get('policy_hold') or {}).get('state') == 'active' for item in (task, prior_task))):
        return False
    settlements = [entry['settlement'] for entry in prior_task.get('history', [])
                   if isinstance(entry.get('settlement'), dict)
                   and entry['settlement'].get('attempt') == attempt.get('number')]
    if (not settlements or settlements[-1].get('evidence_class') != SETTLEMENT_EVIDENCE_CLASS
            or not isinstance(settlements[-1].get('native_end'), dict)):
        return False
    for episode in [task.get('quota_episode'), *(task.get('quota_episode_history') or [])]:
        if not isinstance(episode, dict) or [episode.get(key) for key in ('task', 'attempt', 'nonce', 'harness')] != [
                prior_task['id'], attempt.get('number'), attempt.get('nonce'), attempt.get('kind')]:
            continue
        grant = episode.get('owner_grant') or {}
        if (grant.get('resolution') == 'authorize_claude_remainder' and grant.get('target') == 'claude'
                and grant.get('task') == prior_task['id'] and grant.get('episode_generation') == episode.get('generation')
                and isinstance(grant.get('decision_sha256'), str) and len(grant['decision_sha256']) == 64
                and isinstance(episode.get('lineage_digest'), str)
                and grant.get('lineage_digest') == episode['lineage_digest']
                and isinstance(episode.get('native_session'), str)
                and settlements[-1].get('native_session') == episode['native_session']):
            return True
    return False


def verify_legacy_reroute(root, task, attempt, kind):
    """D04/Q40 (plan V5/N7): a provider change after an attempt needs that attempt's own proof.

    Only a local Claude attempt qualifies: its bound main+sidechain transcript is complete
    with no policy event, its writer is settled, and it holds a structured quotaLimits
    exhaustion with a future reset. Codex/agy post-start coverage is never clear; remote and
    Agent-tool attempts have no execution-host coverage adapter (coverage_unverified). Pane,
    dialog or error text is never read here, so it can never route.
    """
    import quota
    if attempt.get('kind') != 'claude':
        return False
    member = attempt.get('placement') or {}
    pane = str(attempt.get('pane') or '')
    if (attempt.get('route', 'herdr') not in {'herdr', 'herdr1', 'hc'}
            or (member.get('target') or {}).get('machine_id') or attempt.get('observed_remote_cwd')
            or pane.startswith('machine:') or REMOTE_HC_PANE.fullmatch(pane)):
        return False
    path, session = attempt.get('observed_source'), attempt.get('observed_session')
    cwd = (attempt.get('execution_context') or {}).get('execution_cwd')
    if not path or not session or not cwd or not attempt.get('created_at'):
        return False
    settlements = [item.get('settlement') for item in task.get('history', [])
                   if (item.get('settlement') or {}).get('attempt') == attempt.get('number')]
    if (not settlements or settlements[-1].get('no_background_work') is not True
            or settlements[-1].get('native_session') != session):
        return False
    if attempt.get('native_started') or task.get('quota_policy') == 'auto-v1':
        if (settlements[-1].get('evidence_class') != SETTLEMENT_EVIDENCE_CLASS or not same_stopped_proof(
                settlements[-1].get('native_end'), verify_stopped_attempt(root, task, attempt))):
            return False
    elif settlements[-1].get('evidence_class') != LEGACY_SETTLEMENT_CLASS:
        return False
    scan = quota.scan_claude(path, session, cwd, attempt['created_at'], settled=True)
    if scan['coverage'] != 'coverage_clear':
        return False
    return any(item['signal'].get('status') == 'exhausted' for item in scan['quota_observations'])


def verify_quota_clearance(root, task, episode, path, sha256):
    """Y5: an unknown-reset Codex interruption clears only by a later registered read-only RPC.

    The inspection must be the task's own fixed-RPC receipt for the interrupted attempt's
    prepared home and binary, observed after the interruption, and still a fresh positive.
    agy has no read-only status source (no generation probes, no usage keys), so it never
    clears this way and keeps waiting for the owner.
    """
    import tasks
    if episode.get('reset') is not None or episode.get('harness') != 'codex':
        return False
    matches = [item for item in task.get('quota_rpc_history', [])
               if item.get('path') == str(path) and item.get('sha256') == sha256]
    if len(matches) != 1:
        return False
    receipt = matches[0]
    attempt = next((item for item in task.get('attempts', []) if item.get('number') == episode.get('attempt')), None)
    if not attempt or attempt.get('kind') != 'codex':
        return False
    plan = attempt.get('launch_plan') or {}
    plan_path = Path(attempt.get('plan') or '')
    if not plan_path.is_absolute() or not plan_path.is_relative_to(Path(root) / task['id']):
        return False
    plan_raw = read_bytes(plan_path, limit=DOC_LIMIT)
    if (hashlib.sha256(plan_raw).hexdigest() != receipt.get('plan_sha256') or json.loads(plan_raw) != plan
            or receipt.get('codex_home') != plan.get('codex_home')):
        return False
    interrupted = datetime.fromisoformat(str(episode.get('observed_at')).replace('Z', '+00:00'))
    observed = datetime.fromisoformat(str(receipt.get('observed_at')).replace('Z', '+00:00'))
    if interrupted.tzinfo is None or observed.tzinfo is None or observed <= interrupted:
        return False
    signal = tasks.registered_codex_signal(root, task, receipt, codex_home=plan['codex_home'],
                                           executable=plan['native_executable'],
                                           at=int(datetime.now(timezone.utc).timestamp()))
    return signal.get('status') == 'available'


def native_file_identity(path):
    """Identity and content digest of one owned native record file, read without following links."""
    import quota
    fd = quota._open_native_stream(path)
    try:
        before = os.fstat(fd)
        digest = hashlib.sha256()
        while True:
            chunk = os.read(fd, 1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
        after = os.fstat(fd)
    finally:
        os.close(fd)
    identity = lambda item: (item.st_dev, item.st_ino, item.st_size, item.st_mtime_ns)
    if identity(before) != identity(after):
        raise ValueError('native record changed while it was read')
    return {'path': str(path), 'device': before.st_dev, 'inode': before.st_ino, 'size': before.st_size,
            'mtime_ns': before.st_mtime_ns, 'sha256': digest.hexdigest()}


def verify_audit_end(root, task, attempt):
    """End-of-interval proof for an exclusion audit: the bound native files and their exact bytes.

    The caller takes it before and after the scan; any append, replacement or new Claude
    sidechain in between makes the two proofs differ, so the audit stays unverified.
    """
    import quota
    # audit_attempt has already required a codex/claude kind, a source path and a session.
    path, session = Path(attempt['observed_source']), attempt['observed_session']
    binding = attempt.get('native_binding')
    if isinstance(binding, dict) and (binding.get('path') != str(path) or binding.get('session') != session):
        raise ValueError('exclusion audit source differs from the native binding')
    files = [path]
    if attempt['kind'] == 'claude':
        files += quota._claude_children(path.parent / session / 'subagents')
    return {'attempt': attempt.get('number'), 'session': session,
            'files': [native_file_identity(item) for item in files]}


def released_rejection(root, task):
    """The owner-released hold whose frozen turn request is the rejected work (Q35/Q49)."""
    import tasks
    hold = task.get('policy_hold') or {}
    if hold.get('state') != 'released':
        released = [item for item in task.get('policy_events', []) if item.get('state') == 'released']
        hold = max(released, key=lambda item: item.get('generation', 0)) if released else {}
    if hold.get('state') != 'released' or not isinstance(hold.get('resolution'), dict):
        raise ValueError('exclusion_scope_unavailable: no owner-released hold names the rejected turn')
    owner = task if hold.get('task') in {None, task['id']} else tasks.read_task(root, hold['task'])
    attempt = next((item for item in owner.get('attempts', []) if item.get('number') == hold.get('attempt')), None)
    turn = ((attempt or {}).get('turn_launch_request') or {}).get('prompt')
    if not isinstance(turn, str) or not turn:
        raise ValueError('exclusion_scope_unavailable: the rejected turn request was not frozen')
    return hold, turn


def verify_continuation_source(root, task, path, sha256):
    """Bind a continuation plan to the rejected attempt's frozen turn request, never to caller text."""
    import agy
    raw = agy.read_regular(path, limit=DOC_LIMIT)
    if hashlib.sha256(raw).hexdigest() != sha256:
        raise ValueError('continuation plan changed')
    document = json.loads(raw)
    if not isinstance(document, dict) or document.get('task') != task['id']:
        raise ValueError('continuation plan belongs to another task')
    hold, turn = released_rejection(root, task)
    return {'task': task['id'], 'owner_epoch': owner_epoch(task), 'target': document.get('target'),
            'rejected_turn': turn, 'rejected_turn_sha256': hashlib.sha256(turn.encode()).hexdigest()}


def verify_continuation_launch(root, task, attempt, prompt):
    """The first attempt after a recorded continuation launches only its allowed, disjoint work."""
    import quota
    receipt = task.get('continuation_receipt') or {}
    exclusions = task.get('denied_operations') or []
    if (receipt.get('target') != attempt.get('kind') or receipt.get('task') != task['id']
            or receipt.get('owner_epoch') != owner_epoch(task)
            or receipt.get('exclusions_digest') != quota.exclusion_digest(exclusions)
            or receipt.get('hold_generation') != (task.get('policy_hold') or {}).get('generation')
            or receipt.get('episode_generation') != (task.get('quota_episode') or {}).get('generation')
            or attempt.get('number') != receipt.get('attempts_at', -1) + 1):
        return False
    proof = verify_continuation_source(root, task, Path(receipt['path']), receipt['sha256'])
    if proof['rejected_turn_sha256'] != receipt.get('source_sha256'):
        return False
    document = json.loads(read_bytes(receipt['path'], limit=DOC_LIMIT))
    allowed, scope = document['allowed_remaining_work'], document['excluded_scope']
    if (not isinstance(prompt, str) or allowed not in prompt or proof['rejected_turn'] in prompt
            or (isinstance(scope, str) and scope in prompt)
            or any(ref and ref in prompt for ref in document['excluded_refs'])):
        return False
    return True


def verify_continuation_dispatch(root, task, args):
    """Open or helper work under exclusions only for the attempt whose turn passed the launch binding."""
    attempt = (task.get('attempts') or [{}])[-1]
    prompt = (attempt.get('turn_launch_request') or {}).get('prompt')
    return prompt is not None and verify_continuation_launch(root, task, attempt, prompt) is True


def verify_lineage_settled(root, task):
    """Require live receiving-state checks for every prior worker and helper."""
    for attempt in task.get('attempts', []):
        if attempt.get('start_unknown'):
            return False
        if attempt.get('helpers'):
            return False
        if attempt.get('native_started'):
            evidence = [item.get('settlement') for item in task.get('history', [])
                        if (item.get('settlement') or {}).get('attempt') == attempt.get('number')]
            if (not evidence or evidence[-1].get('no_background_work') is not True
                    or evidence[-1].get('evidence_class') != SETTLEMENT_EVIDENCE_CLASS
                    or evidence[-1].get('attributed_live_pids') != []
                    or evidence[-1].get('scan_counts') != (evidence[-1].get('native_end') or {}).get('attribution_scan', {}).get('counts')):
                return False
            if not same_stopped_proof(evidence[-1].get('native_end'), verify_stopped_attempt(root, task, attempt)):
                return False
        elif attempt.get('placement'):
            return False
        elif any(attempt.get(field) for field in ('pane', 'terminal_id', 'session', 'native_session', 'observed_session')):
            return False
        elif task.get('state') in {'starting', 'running', 'reviewing', 'needs-user'}:
            return False
    return True


def verify_settled_helpers(root, task, attempt):
    return not bool(attempt.get('helpers'))


def verify_quota_stop_settled(root, task):
    return bool(task.get('worker_settled')) and verify_lineage_settled(root, task)


def verify_agy_settlement(root, task, attempt, session):
    if attempt.get('kind') != 'agy' or not re.fullmatch(
            r'[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}', str(session)):
        raise ValueError('agy settlement session identity is invalid')
    return verify_stopped_attempt(root, task, attempt)


def start_worker(root, task, args, save_task):
    """Start only a receipted shell, journaling intent before sending a native launch."""
    import tasks
    from types import SimpleNamespace
    if task.get('quota_policy') != 'auto-v1':
        raise ValueError('legacy managed native-start verification is unavailable')
    procid.require_linux('the herdr1 managed start proof')
    attempt = task['attempts'][-1]
    member = attempt.get('placement') or {}
    target = member.get('target') or {}
    if (attempt.get('binding_state') != 'allocated_not_started' or target.get('route') != 'herdr1'
            or target.get('machine_id') or member.get('state') != 'ready'):
        raise ValueError('worker-start requires a bound, unused local Herdr shell')
    if attempt.get('native_start') or attempt.get('native_started') or attempt.get('start_unknown'):
        raise ValueError('native start already exists or is ambiguous; never start twice')
    native_args = SimpleNamespace(hc_session=None, herdr_session=target['session'], machine=None,
                                  launch_file=Path((member.get('launch_binding') or {}).get('path') or ''))
    backend = adapter(task['owner'], native_args)
    backend.dispatch_recheck = lambda: recheck_dispatch(root, task, attempt, args)
    shell = verify_allocated_shell(root, task, attempt, member['pane'], member['terminal_id'])
    launch = launch_recipe(root, task, attempt, native_args)
    binding = member['launch_binding']
    if (hashlib.sha256(read_bytes(native_args.launch_file, limit=1024 * 1024)).hexdigest() != binding['sha256']
            or hashlib.sha256(compact(launch).encode()).hexdigest() != binding['recipe_sha256']):
        raise ValueError('worker-start launch binding changed')
    names = launch.get('env_unset') or []
    if any(not isinstance(name, str) or not re.fullmatch(r'[A-Z_][A-Z0-9_]*', name) for name in names):
        raise ValueError('worker-start environment unset name is invalid')
    if names:
        command = shlex.join(['unset', *names])
        backend.before_mutation()
        # herdr prints nothing when `pane run` succeeds, so there is no JSON to parse.
        backend.call('pane', 'run', member['native_pane'], command, raw=True)
        deadline = time.monotonic() + 60
        while True:
            visible = backend.call('pane', 'read', member['native_pane'], '--source', 'recent-unwrapped',
                                   '--lines', '5', raw=True)
            lines = [line for line in visible.splitlines() if line.strip()]
            if lines and command not in lines[-1]:
                break
            if time.monotonic() >= deadline:
                raise ValueError('worker shell did not return to its prompt after environment setup')
            time.sleep(.1)
    if verify_allocated_shell(root, task, attempt, member['pane'], member['terminal_id']) != shell:
        raise ValueError('worker shell changed after environment setup')
    recheck_dispatch(root, task, attempt, args)
    ticks = int(time.clock_gettime(time.CLOCK_BOOTTIME) * os.sysconf('SC_CLK_TCK'))
    token = secrets.token_hex(32)
    token_hash = hashlib.sha256(token.encode()).hexdigest()
    intent_at = datetime.now(timezone.utc).isoformat()
    selection_hash = (task.get('quota_selection') or {}).get('source', {}).get('sha256')
    shell_hash = hashlib.sha256(compact(shell).encode()).hexdigest()
    identity = task['quota_selection']['context']['plans'][attempt['kind']]
    holder = start_holder()
    intent = {'kind': 'start_intent', 'task_id': task['id'], 'attempt': attempt['number'],
              'nonce': attempt['nonce'], 'allocation_id': member['allocation_id'],
              'intent_token_sha256': token_hash, 'intent_boot_ticks': ticks,
              'intent_at': intent_at,
              'selection_source_sha256': selection_hash, 'recipe_sha256': binding['recipe_sha256'],
              'shell_proof_sha256': shell_hash, 'native_executable': identity['native_executable'],
              'native_executable_stat': identity['native_executable_stat']}
    task['lineage']['index_head'] = tasks.append_lineage_index(root, task['origin'], intent,
                                                               expected_head=task['lineage']['index_head'])
    attempt['native_start'] = {'state': 'intent', 'intent_token_sha256': token_hash, 'intent_boot_ticks': ticks,
                               'intent_at': intent_at,
                               'selection_source_sha256': selection_hash, 'holder': holder}
    tasks.advance_selection(root, task, pending_start=token)
    save_task(root, task)
    args._pending_start = token
    try:
        backend.before_mutation()
        response = backend.call('agent', 'start', member['agent_name'], '--kind', attempt['kind'],
                                '--pane', member['native_pane'], '--', *launch['argv'][1:], timeout=35)
        launcher = None
        if attempt['kind'] == 'codex':
            installed = (attempt.get('launch_plan') or {}).get('installed_codex')
            if not isinstance(installed, dict) or inspect_installed_codex(Path.home()) != installed:
                raise ValueError('Codex launcher installation changed before process verification')
            launcher = installed['launcher']
        process = attest_live_process(identity['native_executable'], identity['native_executable_stat'],
                                     launch['argv'], lambda: native_worker_foreground(backend, member), launcher=launcher,
                                     search_path=(launch.get('env_set') or {}).get('PATH'), cwd=launch.get('cwd'))
        if int(process['start_identity']) <= ticks:
            raise ValueError('native process predates its start intent')
        doc = {'schema': 'native-start-v1', 'task': task['id'], 'attempt': attempt['number'],
               'nonce': attempt['nonce'], 'allocation_id': member['allocation_id'],
               'intent_token_sha256': token_hash, 'intent_boot_ticks': ticks,
               'intent_at': intent_at,
               'selection_source_sha256': selection_hash, 'recipe_sha256': binding['recipe_sha256'],
               'shell_proof_sha256': shell_hash, 'response': response, 'process': process}
        path = Path(root) / task['id'] / ('placement-' + str(attempt['number'])) / (member['allocation_id'] + '.start.json')
        receipt_path, receipt_sha = receipt(path, doc)
        task['lineage']['index_head'] = tasks.append_lineage_index(root, task['origin'],
            {'kind': 'start', 'task_id': task['id'], 'attempt': attempt['number'], 'nonce': attempt['nonce'],
             'allocation_id': member['allocation_id'], 'start_receipt_sha256': receipt_sha},
            expected_head=task['lineage']['index_head'])
        attempt['native_start'].update(state='started', receipt=receipt_path, receipt_sha256=receipt_sha)
        attempt['native_started'] = True
        attempt['binding_state'] = 'native_started'
        tasks.advance_selection(root, task)
        save_task(root, task)
        return {'native_start': {'state': 'started', 'receipt': receipt_path, 'sha256': receipt_sha}}
    except (ValueError, OSError, KeyError, TypeError, subprocess.SubprocessError):
        attempt['start_unknown'] = True
        attempt['native_start']['state'] = 'unknown'
        task.pop('quota_selection', None)
        task['lineage']['index_head'] = tasks.append_lineage_index(root, task['origin'],
            {'kind': 'ambiguous_start', 'task_id': task['id'], 'attempt': attempt['number'], 'nonce': attempt['nonce'],
             'allocation_id': member['allocation_id']}, expected_head=task['lineage']['index_head'])
        save_task(root, task)
        raise
    finally:
        args._pending_start = None


def record_helper_observation(root,helper):
    member=helper['placement']
    registry=read_registry(root)
    group=history_group(registry,member['group_key'],member['generation'])
    matches=[item for item in group['members'] if item['allocation_id']==member['allocation_id']]
    if len(matches)!=1: raise ValueError('helper registration lost its allocation membership')
    matches[0].update(observed_kind=helper['kind'],observed_agent_name=helper.get('agent'))
    save_registry(root,registry)


def ledger_reconciled(root,member):
    task=ledger_task(root,member['task_id'])
    matches=[a for a in task['attempts'] if a['number']==member['attempt']]
    if len(matches)!=1: raise ValueError('displaced member has no unique ledger attempt')
    attempt=matches[0]
    records=[attempt] if member['role']=='worker' else attempt.get('helpers',[])
    matches=[r for r in records if (r.get('placement') or {}).get('allocation_id')==member['allocation_id']]
    if len(matches)!=1 or any(matches[0]['placement'].get(key)!=member.get(key) for key in
            ('pane','terminal_id','creator_owner','creation_receipt','creation_sha256','native_receipt','native_sha256')):
        raise ValueError('displaced member ledger/receipt association changed')
    current=task['attempts'][-1]['number']==member['attempt']
    received=(current and bool(task.get('envelope_receipt'))) or any(
        event.get('attempt')==member['attempt'] and event.get('envelope_receipt') for event in task.get('history',[]))
    settled=(current and task.get('worker_settled') and re.fullmatch(r'[0-9a-f-]{36}',
        attempt.get('native_session') or attempt.get('observed_session') or '')) or any(
        event.get('settlement',{}).get('attempt')==member['attempt']
        and event['settlement'].get('no_background_work') is True
        and re.fullmatch(r'[0-9a-f-]{36}',event['settlement'].get('native_session') or '') for event in task.get('history',[]))
    if not received and not settled:
        raise ValueError('displaced active attempt needs received envelope or explicit native-UUID settlement')


def displaced_inventory(root,group,backend,inventory):
    known={member.get('terminal_id') for member in [group['anchor'],*group['members']]}
    space=inventory['spaces'].get(group['workspace_id'])
    if space:
        if any(item.get('terminal_id') not in known for item in space['panes']):
            raise ValueError('unreceipted occupant in displaced group')
        if isinstance(backend,Hc):
            for tab in space['tabs']:owned_tab(tab)
    if isinstance(backend,Hc) and any(item.get('state')=='live'
            and item.get('labels',{}).get('herdr.space')==group['workspace_id']
            and item.get('address') not in known for item in inventory['terminals'].values()):
        raise ValueError('unreceipted displaced terminal outside document')
    observed=[]
    for member in [group['anchor'],*group['members']]:
        validate_record(root,backend,member)
        if member['role']!='anchor':
            ledger_reconciled(root,member)
        if isinstance(backend,Herdr):
            found=[p for p in inventory['panes'].values() if p.get('terminal_id')==member['terminal_id']]
            if len(found)>1: raise ValueError('ambiguous displaced native terminal')
            if not found:
                if member.get('native_pane') in inventory['panes'] or any(
                        p.get('name')==member.get('observed_agent_name',member.get('agent_name')) for p in inventory['panes'].values()):
                    raise ValueError('displaced terminal/name was replaced')
                observed.append(dict(allocation_id=member['allocation_id'],state='absent'));continue
            item=found[0]
            process=backend.call('pane','process-info','--pane',item['pane_id'])['result']['process_info']
            lead=primary_foreground_process(process)
            if lead is None:
                raise ValueError('incomplete displaced foreground identity')
            if member['role']!='anchor':
                if item.get('agent'):
                    agent=backend.call('agent','get',item['pane_id'])['result']['agent']
                    if (agent.get('terminal_id')!=member['terminal_id']
                            or agent.get('agent')!=member.get('observed_kind',member['kind'])
                            or agent.get('name')!=member.get('observed_agent_name',member.get('agent_name'))
                            or agent.get('agent_status') not in {'idle','done'}):
                        raise ValueError('displaced native agent is unsettled or replaced')
                elif lead['pid']!=process.get('shell_pid'):
                    raise ValueError('displaced foreground is not a settled shell')
            observed.append(dict(allocation_id=member['allocation_id'],state='live',pane=item['pane_id'],
                terminal_id=item['terminal_id'],workspace_id=item['workspace_id'],tab_id=item.get('tab_id'),
                foreground_pid=lead['pid'],foreground=process_facts(lead.get('argv'))))
        else:
            item=inventory['terminals'].get(member['pane'])
            if item is None:
                observed.append(dict(allocation_id=member['allocation_id'],state='absent'));continue
            if (member.get('core_id')!=backend.target['socket_or_core']
                    or item.get('address')!=member['pane'] or item.get('created_ms')!=member['created_ms']):
                raise ValueError('displaced hc creation identity was replaced')
            if item['state']=='live' and member['role']!='anchor':
                status=(item.get('status') or {}).get('state')
                plain_shell=(not item.get('reported') and item.get('status') is None
                    and (item.get('foreground') or {}).get('pid')==item.get('pid')
                    and process_facts(item.get('argv'))['program'] in {'sh','bash','zsh','fish','nu'})
                if item.get('name')!=member['agent_name'] or (status not in {'idle','done'} and not plain_shell):
                    raise ValueError('displaced hc program is unsettled/replaced')
            location=inventory['panes'].get(member['pane'],{})
            observed.append(dict(allocation_id=member['allocation_id'],state=item['state'],pane=member['pane'],
                created_ms=item['created_ms'],core_id=member['core_id'],workspace_id=location.get('workspace_id'),tab_id=location.get('tab_id')))
    return observed


def visibility_report(root, args):
    """Read-only: what the herdr-app document shows of every group the verified owner created here.

    One complete inventory (hc ls/get and one doc.get); nothing is written. Groups of other creators or
    other targets are not listed.
    """
    backend = adapter(args.owner, args)
    if not isinstance(backend, Hc):
        raise ValueError('the visibility report reads the herdr-app document of the hc route')
    registry = read_registry(root)
    inventory = backend.inventory()
    document = inventory['document']
    groups, missing = [], []
    for key in sorted(registry['groups']):
        group = registry['groups'][key]
        if group.get('creator_owner') != args.owner or group.get('target') != backend.target:
            continue
        spaces = [s for s in document['spaces'] if group.get('workspace_id') and s['id'] == group['workspace_id']]
        members = []
        for member in [group['anchor'], *group['members']]:
            if not member.get('pane'):
                continue
            state = (inventory['terminals'].get(member['pane']) or {}).get('state', 'absent')
            seen = document_visibility(document, group, member)
            row = dict(allocation_id=member['allocation_id'], role=member['role'], task_id=member.get('task_id'),
                       tab_id=member.get('tab_id'), tab_name=member.get('label'), pane=member['pane'],
                       terminal_state=state, tab_present=seen['tab'], pane_present=seen['pane'],
                       visible=all(seen.values()))
            members.append(row)
            if state == 'live' and not row['visible']:
                missing.append(dict(group_key=key, generation=group['generation'], allocation_id=row['allocation_id'],
                                    role=row['role'], task_id=row['task_id'], pane=row['pane'],
                                    absent=[part for part in ('space', 'tab', 'pane') if not seen[part]]))
        entry = dict(group_key=key, generation=group['generation'], state=group['state'],
                     workspace_id=group.get('workspace_id'), space_name=space_name(group),
                     space_present=bool(spaces), document_space_name=spaces[0].get('name') if spaces else None,
                     members=members)
        if (group['state'] == 'ready' or layout_displaced(group)) and any(item['group_key'] == key for item in missing):
            entry['next'] = ('tasks.py group-reconcile --owner %s --hc-session %s --group-key %s --generation %s '
                             '--evidence <file>' % (args.owner, backend.target['session'], key, group['generation']))
        groups.append(entry)
    return dict(read_only=True, owner=args.owner, target=backend.target, groups=groups, missing=missing)


def layout_displaced(group):
    """Whether the group's only displacement is its absent layout (layout_drift), never reconciled."""
    return (group.get('state') == 'displaced' and not group.get('reconciliation')
            and group.get('drift') == layout_drift(group))


def republish_group(root, registry, group, backend, args):
    """Put a ready hc generation's missing space or member tabs back into the herdr-app document.

    The writes are worker-open's: Hc.publish (version-checked doc.set, three conflict rereads, readback),
    then a fresh inventory must show every republished allocation. Nothing is run, killed or moved.

    A group displaced only because its space left the document (layout_displaced, review N1) is
    republished the same way. It returns to ready only when every reconcile_group check passes on
    the fresh inventory; until then the registry keeps it displaced with its layout drift, or with
    the displacement reconcile_group found.
    """
    if group['target'] != backend.target or group['generation'] != args.generation:
        raise ValueError('republication requires this exact ready target/generation')
    displaced = layout_displaced(group)
    if group['state'] != 'ready' and not displaced:
        raise ValueError('republication requires a ready group or one displaced only by its absent layout')
    evidence = Path(args.evidence)
    if not evidence.is_absolute() or not evidence.is_relative_to(Path(root)):
        raise ValueError('reconciliation evidence must be a contained absolute regular artifact')
    digest = hashlib.sha256(read_bytes(evidence)).hexdigest()
    check_receipt(group)
    anchor = group['anchor']
    validate_record(root, backend, anchor)
    if group['workspace_id'] != anchor['workspace_id']:
        raise ValueError('group workspace differs from anchor receipt')
    inventory = backend.inventory()
    if group['workspace_id'] in controller_spaces(root, backend, inventory):
        raise ValueError('controller space is forbidden')
    if backend.locate(anchor, inventory) is None:
        raise ValueError('the anchor terminal is gone; the next worker-open opens a new generation')
    absent, skipped = [], []
    for member in [anchor, *group['members']]:
        if not member.get('pane'):
            continue
        if member is not anchor:
            if member.get('state') != 'ready' and member.get('publication_state') != 'done':
                skipped.append(dict(allocation_id=member['allocation_id'],
                                    reason='publication unresolved; finish it with worker-open or recover-start'))
                continue
            validate_record(root, backend, member)
        item = backend.locate(member, inventory)
        if item is None:
            skipped.append(dict(allocation_id=member['allocation_id'], reason='terminal finished or removed'))
            continue
        if relocated(backend, member, item):
            raise ValueError('a live member was moved; never relocate it: '+member['allocation_id'])
        seen = document_visibility(inventory['document'], group, member)
        if not all(seen.values()):
            absent.append((member, seen))
    if not absent and not displaced:
        return dict(reconciled=True, republished=[], skipped=skipped, group_key=group['key'],
                    generation=group['generation'])
    if not absent:
        restored = restore_layout_displaced(root, registry, group, backend, args, inventory, None)
        return dict(reconciled=True, republished=[], skipped=skipped, group_key=group['key'],
                    generation=group['generation'], restored=restored)
    publications = []
    for member, seen in absent:
        publications.append(dict(allocation_id=member['allocation_id'], before=seen,
                                 result=backend.publish(group, member)))
    after = backend.inventory()
    for member, _ in absent:
        require_visible(after['document'], group, member)
    backend.anchor_ok(anchor, backend.locate(anchor, after))
    identity = secrets.token_hex(16)
    body = dict(version=1, purpose='missing-layout-republication', owner=args.owner, target=backend.target,
                group_key=group['key'], generation=group['generation'], space_name=space_name(group),
                evidence=dict(path=str(evidence), sha256=digest), republished=publications, skipped=skipped)
    path = Path(root)/'worker-spaces'/group['key']/('g'+str(group['generation']))/('republished-'+identity+'.json')
    write_json(path, body, exclusive=True)
    record = dict(id=identity, path=str(path), sha256=hashlib.sha256(read_bytes(path)).hexdigest())
    group.setdefault('republications', []).append(record)
    save_registry(root, registry)
    result = dict(reconciled=True, republished=[item['allocation_id'] for item in publications], skipped=skipped,
                  group_key=group['key'], generation=group['generation'], receipt=record)
    if displaced:
        result['restored'] = restore_layout_displaced(root, registry, group, backend, args, backend.inventory(), record)
    return result


def restore_layout_displaced(root, registry, group, backend, args, inventory, record):
    """Return a layout-displaced group to ready once its space is back (republish_group).

    Every reconcile_group check runs on the given inventory. A refusal that records no displacement
    of its own leaves the group displaced with its layout drift, so group-reconcile can run again.
    """
    drift = group.pop('drift')
    group['state'] = 'ready'
    try:
        state = reconcile_group(root, registry, group, backend, inventory)
    except ValueError:
        if group['state'] == 'ready':
            group['state'], group['drift'] = 'displaced', drift
            save_registry(root, registry)
        raise
    if state != 'ready':
        raise ValueError('group layout is gone; the next allocation opens a new generation')
    restoration = dict(at=datetime.now(timezone.utc).isoformat(), owner=args.owner, drift=drift)
    if record:
        restoration['republication'] = record['id']
    group.setdefault('restorations', []).append(restoration)
    save_registry(root, registry)
    return restoration


def reconcile_container(root,args):
    if getattr(args,'report',False):
        if any(getattr(args,name,None) is not None for name in ('group_key','generation','evidence')):
            raise ValueError('group-reconcile --report takes only --owner and --hc-session')
        return visibility_report(root,args)
    if any(getattr(args,name,None) is None for name in ('group_key','generation','evidence')):
        raise ValueError('group-reconcile needs --group-key, --generation and --evidence (or --report)')
    backend=adapter(args.owner,args)
    registry=read_registry(root)
    group=registry['groups'].get(args.group_key)
    if not group or group['creator_owner']!=args.owner or args.group_key!=group['key'] or group['key']!=group_key(args.owner,backend.target):
        raise ValueError('only the verified creator/controller can reconcile this group')
    if (group['state']=='ready' or layout_displaced(group)) and isinstance(backend,Hc):
        return republish_group(root,registry,group,backend,args)
    if group['target']!=backend.target or group['generation']!=args.generation or group['state']!='displaced':
        raise ValueError('reconciliation requires this exact displaced target/generation')
    evidence=Path(args.evidence)
    if not evidence.is_absolute() or not evidence.is_relative_to(Path(root)):
        raise ValueError('reconciliation evidence must be a contained absolute regular artifact')
    digest=hashlib.sha256(read_bytes(evidence)).hexdigest()
    check_receipt(group)
    observed=displaced_inventory(root,group,backend,backend.inventory())
    identity=secrets.token_hex(16)
    body=dict(version=1,purpose='displaced-generation-reconciliation',owner=args.owner,
        target=backend.target,group_key=args.group_key,generation=args.generation,
        evidence=dict(path=str(evidence),sha256=digest),observed=observed)
    path=Path(root)/'worker-spaces'/args.group_key/('g'+str(args.generation))/('reconciled-'+identity+'.json')
    write_json(path,body,exclusive=True)
    group['reconciliation']=dict(id=identity,path=str(path),sha256=hashlib.sha256(read_bytes(path)).hexdigest())
    save_registry(root,registry)
    return dict(reconciled=True,group_key=args.group_key,generation=args.generation,receipt=group['reconciliation'],observed=observed)


def restore_group(root, args):
    """Return a group to service when its recorded displacement names no location.

    Such a record came from a live hc member without a layout leaf, which is not a move. Every
    group check must pass again on a fresh inventory. Any other displacement needs group-reconcile.
    """
    backend = adapter(args.owner, args)
    registry = read_registry(root)
    group = registry['groups'].get(args.group_key)
    if (not group or group['creator_owner'] != args.owner or group['target'] != backend.target
            or group['generation'] != args.generation):
        raise ValueError('only the verified creator/controller can restore this exact generation')
    drift = group.get('drift') or {}
    flagged = [member for member in group['members'] if member['allocation_id'] == drift.get('allocation_id')]
    if (group['state'] != 'displaced' or group.get('reconciliation') or len(flagged) != 1
            or drift != dict(allocation_id=flagged[0]['allocation_id'], pane=flagged[0].get('pane'),
                             workspace_id=None, tab_id=None)):
        raise ValueError('only a displacement recorded without a location can be restored; use group-reconcile')
    # On disk the group stays displaced until every check below has passed.
    group['state'] = 'ready'
    if reconcile_group(root, registry, group, backend, backend.inventory()) != 'ready':
        raise ValueError('group layout is gone; the next allocation opens a new generation')
    group.setdefault('restorations', []).append(dict(at=datetime.now(timezone.utc).isoformat(),
                                                     owner=args.owner, drift=group.pop('drift')))
    save_registry(root, registry)
    return dict(restored=True, group_key=args.group_key, generation=args.generation, drift=drift)


def validate_reconciliation(root,group,backend):
    reference=group['reconciliation']
    expected=Path(root)/'worker-spaces'/group['key']/('g'+str(group['generation']))/('reconciled-'+reference['id']+'.json')
    body=read_reference(root,reference,expected)
    if (body.get('owner')!=backend.owner or body.get('target')!=backend.target
            or body.get('group_key')!=group['key'] or body.get('generation')!=group['generation']):
        raise ValueError('reconciliation receipt owner/target/generation differs')
    evidence=body['evidence']
    if hashlib.sha256(read_bytes(evidence['path'])).hexdigest()!=evidence['sha256']:
        raise ValueError('reconciliation evidence changed')
    displaced_inventory(root,group,backend,backend.inventory())


def settlement_location(root, record, pane):
    member = record['placement']
    try:
        validate_record(root,receipt_adapter(member['target']),member)
        group = history_group(read_registry(root), member['group_key'], member['generation'])
        return (group['state'] == 'ready' and not record.get('placement_drift')
                and pane.get('pane_id') == member.get('native_pane', member['pane'])
                and pane.get('tab_id') == member['tab_id']
                and pane.get('workspace_id', member['workspace_id']) == member['workspace_id']
                and pane.get('terminal_id') == member['terminal_id'])
    except (ValueError, OSError, KeyError, TypeError):
        return False


def transfer_supervision(root, task, successor):
    registry = read_registry(root)
    changed = False
    for attempt in task.get('attempts', []):
        for record in [attempt, *attempt.get('helpers', [])]:
            member = record.get('placement')
            if not member:
                continue
            if record is attempt and unstarted_reserved_placement(root, task, attempt, registry=registry):
                continue
            validate_record(root,receipt_adapter(member['target']),member)
            group = history_group(registry, member['group_key'], member['generation'])
            if group['key'] != group_key(group['creator_owner'], group['target']) or member['target'] != group['target']:
                raise ValueError('handoff placement target/creator differs')
            found = [m for m in group['members'] if m['allocation_id'] == member['allocation_id']
                     and m['task_id'] == task['id'] and m['attempt'] == attempt['number']]
            if len(found) != 1 or any(found[0].get(k) != member.get(k) for k in
                    ('creator_owner', 'target', 'pane', 'terminal_id', 'creation_receipt', 'creation_sha256', 'native_receipt', 'native_sha256')):
                raise ValueError('handoff has no matching immutable allocation')
            found[0]['supervisor_owner'] = successor
            group['supervisor_owner'] = successor
            changed = True
    if changed:
        save_registry(root, registry)


class RetirementRefused(ValueError):
    """A retirement gate refusal. `reason` names the ledger step that clears it:
    state, receive, observe, settle or placement (tasks.py retirable maps it to a command)."""

    def __init__(self, reason, message):
        super().__init__(message)
        self.reason = reason


def retirement_gate(task,model_matches=lambda requested,observed:requested==observed,ordinal=None):
    """The completion/settlement and allocation gate that placement-prune and tasks.py retirable share.

    Returns the latest attempt's record (or its helper with `ordinal`) whose hc allocation may be
    retired; raises RetirementRefused otherwise. Reads only the task record.
    """
    if task['state'] not in {'reviewing','needs-user','accepted','cancelled'}:
        raise RetirementRefused('state','individual pruning requires completion/settlement evidence')
    attempt=task['attempts'][-1]
    if task['state']=='reviewing':
        if not task.get('envelope_receipt'):
            raise RetirementRefused('receive','reviewing worker needs envelope and matching observation before retirement')
        if (not model_matches(attempt.get('requested_model'),attempt.get('observed_model'))
                or attempt.get('observed_effort') != attempt.get('effort')):
            raise RetirementRefused('observe','reviewing worker needs envelope and matching observation before retirement')
    if task['state']=='needs-user' and (not task.get('worker_settled')
            or not re.fullmatch(r'[0-9a-f-]{36}',attempt.get('native_session') or attempt.get('observed_session') or '')):
        raise RetirementRefused('settle','needs-user retirement requires explicit settlement and native UUID')
    record=attempt
    if ordinal:
        matches=[h for h in attempt.get('helpers',[]) if h.get('ordinal')==ordinal]
        if len(matches)!=1: raise RetirementRefused('placement','no uniquely recorded helper ordinal')
        record=matches[0]
    member=record.get('placement')
    if not member or member['target']['route']!='hc' or member['role']=='anchor':
        raise RetirementRefused('placement','prune only a receipted hc worker/helper allocation')
    return record


def prune_preconditions(root,task,backend_for,model_matches=lambda requested,observed:requested==observed,
                        ordinal=None,inventory=None,spaces=None,registry=None):
    """Every refusal placement-prune makes before prune_finished, without writing anything.

    prune_placement and tasks.py retirable both run it, so the two cannot drift. backend_for() builds
    the backend after the retirement gate passes (prune_placement's caller proof comes second, as it
    always did). A caller that checks many rows passes one backend inventory and, per root, one
    controller_spaces set and one registry; prune_placement passes none and reads them here, in the
    old order.
    Returns (record, member, backend, registry, group, inventory); raises ValueError on a refusal.
    """
    record=retirement_gate(task,model_matches,ordinal)
    member=record['placement']
    backend=backend_for()
    if backend.target!=member['target']: raise ValueError('prune target differs from original allocation')
    validate_record(root,backend,member)
    registry=read_registry(root) if registry is None else registry
    group=history_group(registry,member['group_key'],member['generation'])
    inventory=backend.inventory() if inventory is None else inventory
    if member['workspace_id'] in (controller_spaces(root,backend,inventory) if spaces is None else spaces):
        raise ValueError('controller group cannot be pruned')
    anchor=backend.locate(group['anchor'],inventory)
    if anchor is None: raise ValueError('retained anchor is absent')
    backend.anchor_ok(group['anchor'],anchor)
    return record,member,backend,registry,group,inventory


def prune_placement(root,task,args,model_matches=lambda requested,observed:requested==observed):
    from types import SimpleNamespace
    selectors=SimpleNamespace(hc_session=args.hc_session,herdr_session=None,machine=None)
    record,member,backend,registry,group,_=prune_preconditions(
        root,task,lambda:adapter(task['owner'],selectors),model_matches,args.ordinal)
    attempt=task['attempts'][-1]
    target=member['target']
    publication=backend.prune_finished(group,member)
    path=Path(root)/task['id']/('placement-retired-'+str(attempt['number']))/(member['allocation_id']+'.json')
    if not path.exists():
        write_json(path,dict(allocation_id=member['allocation_id'],target=target,pane=member['pane'],
            created_ms=member['created_ms'],publication=publication),exclusive=True)
    stored=json.loads(read_bytes(path))
    if stored.get('allocation_id')!=member['allocation_id'] or stored.get('target')!=target:
        raise ValueError('retirement receipt belongs to a different allocation')
    record['placement_retired']=dict(path=str(path),sha256=hashlib.sha256(read_bytes(path)).hexdigest())
    for item in group['members']:
        if item['allocation_id']==member['allocation_id']: item['state']='retired'
    if all(item.get('state')=='retired' for item in group['members']): group['state']='retained'
    save_registry(root,registry)
    return dict(publication=publication,retained_anchor=group['anchor']['pane'],receipt=record['placement_retired'])
