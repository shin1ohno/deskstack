"""Read bounded Antigravity native evidence; never execute transcript content."""

from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
from urllib.parse import quote, unquote, urlsplit

VARIANTS = {
    'gemini-4-hydrogen-low': 'low',
    'gemini-4-hydrogen-medium': 'medium',
    'gemini-4-hydrogen-high': 'high',
    'gemini-4-neon-high': 'high',
    'gemini-4-neon-xhigh': 'xhigh',
}
UUID = re.compile(r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z')
TRUNCATED_MARKER = re.compile(r'<truncated \d+ bytes>')
LIMIT = 16 * 1024 * 1024


def stat_identity(info):
    """Return bounded stat identity fields for a verified regular file."""
    return {'device': info.st_dev, 'inode': info.st_ino,
            'size': info.st_size, 'mtime_ns': info.st_mtime_ns}


def is_stat_identity(value):
    """Check whether value is an un-spoofed stat identity dictionary."""
    keys = ('device', 'inode', 'size', 'mtime_ns')
    return (isinstance(value, dict) and set(value) == set(keys)
            and all(type(value[key]) is int and value[key] >= 0 for key in keys))


def executable_stat(path):
    """Inspect a direct native binary via stat without executing or hashing bytes."""
    fd = _open_regular(path)
    try:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode) or not before.st_mode & 0o111:
            raise ValueError('native executable must be a regular executable')
        after = os.fstat(fd)
        current = os.stat(path, follow_symlinks=False)
        identity = lambda item: (item.st_dev, item.st_ino, item.st_size, item.st_mtime_ns)
        if identity(before) != identity(after) or identity(before) != identity(current):
            raise ValueError('native executable changed during stat')
        return stat_identity(before)
    finally:
        os.close(fd)


def _catalog_document(raw):
    try:
        doc = json.loads(raw)
    except (ValueError, UnicodeDecodeError) as error:
        raise ValueError('agy catalog is not valid JSON') from error
    if (not isinstance(doc, dict) or set(doc) != {'schema', 'executable', 'executable_stat', 'models'}
            or doc['schema'] != 'agy-catalog-v1' or not isinstance(doc['executable'], str)
            or not Path(doc['executable']).is_absolute() or not is_stat_identity(doc['executable_stat'])
            or not isinstance(doc['models'], list)):
        raise ValueError('agy catalog metadata is invalid')
    return doc


def _catalog_lists(doc, model, effort):
    family = 'Hydrogen' if 'hydrogen' in model else 'Neon'
    level = 'XHigh' if effort == 'xhigh' else effort.capitalize()
    # agy 1.5.28 prints "Gemini <family> (<Effort>)"; catalogs saved earlier carry "Gemini 4 ...".
    expected_labels = {'Gemini ' + family + ' (' + level + ')', 'Gemini 4 ' + family + ' (' + level + ')'}
    matches = [row for row in doc['models'] if isinstance(row, dict) and row.get('id') == model]
    return len(matches) == 1 and matches[0].get('label') in expected_labels


def catalog(path, model, effort):
    """Validate a saved native models projection and its executable identity."""
    variant(model, effort)
    raw = read_regular(path, limit=1024 * 1024)
    doc = _catalog_document(raw)
    if not _catalog_lists(doc, model, effort):
        raise ValueError('agy model or label is not in the saved native catalog')
    binary_stat = executable_stat(doc['executable'])
    if binary_stat != doc['executable_stat']:
        raise ValueError('agy catalog executable stat changed')
    return {'catalog_path': str(path), 'catalog_sha256': hashlib.sha256(raw).hexdigest(),
            'native_executable': doc['executable'], 'native_executable_stat': binary_stat}


def catalog_variants(path, expected_sha256):
    """Return the owner variants a pinned saved catalog lists by both id and label.

    The caller confines the path; the bytes must still hash to the digest the plan froze.
    """
    raw = read_regular(path, limit=1024 * 1024)
    if hashlib.sha256(raw).hexdigest() != expected_sha256:
        raise ValueError('agy catalog changed since preparation')
    doc = _catalog_document(raw)
    if executable_stat(doc['executable']) != doc['executable_stat']:
        raise ValueError('agy catalog executable stat changed')
    return frozenset(pair for pair in VARIANTS.items() if _catalog_lists(doc, *pair))


def verify_frozen_plan(root, task, attempt, owner_epoch):
    """Recheck the task-bound native catalog and executable without launching agy."""
    plan = attempt.get('default_launch_plan')
    origin = task.get('origin') or {}
    if not isinstance(plan, dict):
        raise ValueError('agy requires a frozen native-default plan')
    route = attempt.get('route')
    expected = {'harness': 'agy', 'route': route, 'cwd': task.get('cwd'),
                'profile': attempt.get('profile'), 'model': attempt.get('model'),
                'effort': attempt.get('effort'), 'task_id': task.get('id'),
                'owner_epoch': owner_epoch, 'origin_receipt_sha256': origin.get('receipt_sha256'),
                'profile_isolated': False, 'launch_ready': False, 'native_route_supported': True,
                'profile_file': None, 'instruction_bytes': None, 'instruction_sha256': None,
                'env_set': {'AGY_CLI_DISABLE_AUTO_UPDATE': 'true'},
                'env_unset': ['CLAUDE_CODE_EFFORT_LEVEL']}
    if (attempt.get('kind', 'agy') != 'agy' or route not in {'hc', 'herdr1'} or not origin.get('receipt_sha256')
            or any(type(plan.get(key)) is not bool for key in
                   ('profile_isolated', 'launch_ready', 'native_route_supported'))
            or any(plan.get(key) != value for key, value in expected.items())
            or not isinstance(plan.get('reason'), str) or not plan['reason'].strip()
            or plan.get('argv') != ['agy', '--model', attempt.get('model'), '--effort', attempt.get('effort')]):
        raise ValueError('agy frozen plan differs from task, attempt or native-default scope')
    path = Path(plan.get('catalog_path') or '')
    task_dir = Path(root) / task['id']
    if not path.is_absolute() or not path.is_relative_to(task_dir):
        raise ValueError('agy catalog must be inside this task directory')
    evidence = catalog(path, attempt['model'], attempt['effort'])
    if any(plan.get(key) != value for key, value in evidence.items()):
        raise ValueError('agy catalog or native executable changed since preparation')
    return evidence


def variant(model, effort):
    if VARIANTS.get(model) != effort or model not in VARIANTS:
        raise ValueError('unsupported agy model or effort')
    return model, effort


def launch_argv(executable, model, effort, log_path, prompt, session=None, *, trusted_worktree=None):
    variant(model, effort)
    if not isinstance(prompt, str) or not prompt or not Path(log_path).is_absolute():
        raise ValueError('agy launch requires a prompt and an absolute log path')
    if session is not None and (not isinstance(session, str) or not UUID.fullmatch(session)):
        raise ValueError('agy resume requires a verified canonical UUID')
    argv = [str(executable)]
    if session is not None:
        argv.extend(['--conversation', session])
    if trusted_worktree is not None:
        if not isinstance(trusted_worktree, str) or not Path(trusted_worktree).is_absolute():
            raise ValueError('agy trusted_worktree must be an absolute path')
        argv.extend(['--settings', json.dumps({'trustedWorkspaces': [trusted_worktree]}, separators=(',', ':'))])
    argv.extend(['--model', model, '--effort', effort, '--log-file', str(log_path),
                 '--prompt-interactive', prompt])
    return argv


def _open_regular(path):
    path = Path(path)
    if not path.is_absolute() or '..' in path.parts:
        raise ValueError('native evidence path must be absolute without traversal')
    directory = os.open('/', os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in path.parts[1:-1]:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
            os.close(directory)
            directory = child
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    finally:
        os.close(directory)
    return fd


def read_regular(path, limit=LIMIT):
    fd = _open_regular(path)
    try:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode) or before.st_size > limit:
            raise ValueError('native evidence must be a bounded regular file')
        chunks = []
        remaining = limit + 1
        while remaining:
            part = os.read(fd, min(remaining, 65536))
            if not part:
                break
            chunks.append(part)
            remaining -= len(part)
        data = b''.join(chunks)
        after = os.fstat(fd)
        if len(data) > limit or (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns):
            raise ValueError('native evidence changed or exceeds the limit')
        current = os.stat(path, follow_symlinks=False)
        if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) != (
                current.st_dev, current.st_ino, current.st_size, current.st_mtime_ns):
            raise ValueError('native evidence path changed during read')
        return data
    finally:
        os.close(fd)


def read_json_lines(path, limit=LIMIT):
    """Read a stable transcript with a per-record, not per-session, limit."""
    fd = _open_regular(path)
    try:
        # Check before fdopen: FileIO raises IsADirectoryError, an uncontrolled refusal.
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError('native transcript must be a regular file')
    except BaseException:
        os.close(fd)
        raise
    with os.fdopen(fd, 'rb') as stream:
        before = os.fstat(stream.fileno())
        records, digest = [], hashlib.sha256()
        while True:
            line = stream.readline(limit + 1)
            if not line:
                break
            if len(line) > limit:
                raise ValueError('native transcript record exceeds the limit')
            if not line.endswith(b'\n'):
                raise ValueError('native transcript has an incomplete record')
            digest.update(line)
            if line.strip():
                records.append(json.loads(line))
        after = os.fstat(stream.fileno())
        if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns):
            raise ValueError('native transcript changed during read')
        current = os.stat(path, follow_symlinks=False)
        if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) != (
                current.st_dev, current.st_ino, current.st_size, current.st_mtime_ns):
            raise ValueError('native transcript path changed during read')
    return records, digest.hexdigest()


def timestamp(value):
    try:
        result = datetime.fromisoformat(value.replace('Z', '+00:00'))
    except (AttributeError, TypeError, ValueError) as error:
        raise ValueError('native timestamp must be an ISO timestamp') from error
    if result.tzinfo is None or result.utcoffset() is None:
        raise ValueError('native timestamp must have a timezone')
    return result


def request(content):
    if not isinstance(content, str) or content.count('<USER_REQUEST>') != 1 or content.count('</USER_REQUEST>') != 1:
        raise ValueError('native user input must have exactly one request wrapper')
    start = content.index('<USER_REQUEST>') + len('<USER_REQUEST>')
    end = content.index('</USER_REQUEST>')
    body = content[start:end]
    if end < start or not body.startswith('\n') or not body.endswith('\n'):
        raise ValueError('invalid native request wrapper boundaries')
    return body[1:-1]


def workspace(uri, cwd):
    if not isinstance(uri, str):
        raise ValueError('workspace URI missing')
    parsed = urlsplit(uri)
    if parsed.scheme != 'file' or parsed.netloc or parsed.query or parsed.fragment:
        raise ValueError('workspace must be a local file URI')
    decoded = unquote(parsed.path, errors='strict')
    path = Path(decoded)
    if not path.is_absolute() or '..' in path.parts or str(path) != decoded:
        raise ValueError('workspace path must be canonical and absolute')
    resolved = path.resolve(strict=True)
    if str(resolved) != decoded or not resolved.is_relative_to(Path(cwd).resolve(strict=True)):
        raise ValueError('workspace path is outside the execution cwd')
    return str(resolved)


def _validated_db_path(path):
    """Validate that an active SQLite summary store and WAL sidecars are un-symlinked user files."""
    path = Path(path)
    if not path.is_absolute() or '..' in path.parts:
        raise ValueError('native summary database path is invalid')
    fd = _open_regular(path)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_size > 256 * 1024 * 1024:
            raise ValueError('native summary database is invalid')
    finally:
        os.close(fd)
    for suffix in ('-wal', '-shm'):
        sidecar = Path(str(path) + suffix)
        try:
            sidecar_info = sidecar.lstat()
        except FileNotFoundError:
            continue
        if (stat.S_ISLNK(sidecar_info.st_mode) or not stat.S_ISREG(sidecar_info.st_mode)
                or sidecar_info.st_uid != os.getuid()):
            raise ValueError('native summary database sidecar is invalid')
    return path


def _sqlite_summary(db_path, session):
    """Read live session summary workspace URIs when conversation_metadata.json has not flushed."""
    if not UUID.fullmatch(session):
        return None
    validated = _validated_db_path(db_path)
    conn = sqlite3.connect(f'file:{quote(str(validated))}?mode=ro', uri=True, timeout=2.0)
    try:
        row = conn.execute(
            'SELECT conversation_id, workspace_uris FROM conversation_summaries WHERE conversation_id = ?',
            (session,),
        ).fetchone()
    finally:
        conn.close()
    if not row:
        return None
    # The native store writes an empty string where the JSON cache writes null.
    return {'ID': row[0], 'WorkspaceURIs': json.loads(row[1]) if row[1] else None}


def _row_content_truncated(row):
    if not isinstance(row, dict):
        return False
    truncated_fields = row.get('truncated_fields')
    if isinstance(truncated_fields, list) and 'content' in truncated_fields:
        return True
    content = row.get('content')
    return isinstance(content, str) and bool(TRUNCATED_MARKER.search(content))


def _hydrate_truncated_inputs(transcript, records):
    """Read sibling transcript_full.jsonl for truncated USER_INPUT rows under the same file guards."""
    truncated_indexes = [
        i for i, row in enumerate(records)
        if (isinstance(row, dict) and row.get('source') == 'USER_EXPLICIT'
            and row.get('type') == 'USER_INPUT' and _row_content_truncated(row))
    ]
    if not truncated_indexes:
        return records, None
    full_path = transcript.with_name('transcript_full.jsonl')
    try:
        full_path.lstat()
    except FileNotFoundError:
        return records, None
    full_records, full_digest = read_json_lines(full_path)
    hydrated = list(records)
    for i in truncated_indexes:
        row = records[i]
        if i >= len(full_records) or not isinstance(full_records[i], dict):
            raise ValueError('native full transcript row mismatch')
        full_row = full_records[i]
        if (full_row.get('source') != row.get('source')
                or full_row.get('type') != row.get('type')
                or full_row.get('created_at') != row.get('created_at')):
            raise ValueError('native full transcript row mismatch')
        if ('step_index' in row or 'step_index' in full_row) and full_row.get('step_index') != row.get('step_index'):
            raise ValueError('native full transcript row mismatch')
        full_content = full_row.get('content')
        if not isinstance(full_content, str):
            raise ValueError('native full transcript content missing')
        compact_content = row.get('content')
        if isinstance(compact_content, str):
            marker = TRUNCATED_MARKER.search(compact_content)
            if marker is not None:
                prefix = compact_content[:marker.start()].rstrip('\n')
                suffix = compact_content[marker.end():].lstrip('\n')
                if not full_content.startswith(prefix) or not full_content.endswith(suffix):
                    raise ValueError('native full transcript does not match compact transcript')
        hydrated[i] = dict(row, content=full_content)
    return hydrated, full_digest


def native_identity(transcript, metadata, cwd, original_prompt, turn_prompt, since, *, reuse=False):
    transcript = Path(transcript)
    if transcript.name != 'transcript.jsonl' or transcript.parent.name != 'logs' or transcript.parent.parent.name != '.system_generated':
        raise ValueError('invalid native transcript layout')
    session = transcript.parent.parent.parent.name
    if not UUID.fullmatch(session) or transcript.parent.parent.parent.parent.name != 'brain':
        raise ValueError('invalid native session path')
    expected_metadata = transcript.parent.parent.parent.parent.parent / 'cache' / 'conversation_metadata.json'
    if Path(metadata) != expected_metadata:
        raise ValueError('metadata does not belong to native transcript root')
    metadata_bytes = read_regular(metadata)
    try:
        records, transcript_digest = read_json_lines(transcript)
        cache = json.loads(metadata_bytes)
        conversations = cache['conversations']
        if not isinstance(conversations, dict):
            raise TypeError('conversations cache must be an object')
        if session in conversations:
            summary = conversations[session]['summary']
            evidence_bytes = metadata_bytes
        else:
            summaries_db = expected_metadata.parent.parent / 'conversation_summaries.db'
            try:
                summaries_db.lstat()
            except FileNotFoundError:
                summary = None
            else:
                summary = _sqlite_summary(summaries_db, session)
            if not isinstance(summary, dict):
                raise KeyError(session)
            evidence_bytes = json.dumps(summary, sort_keys=True).encode()
        if summary['ID'] != session:
            raise ValueError('cache session mismatch')
        uris = summary['WorkspaceURIs']
        # agy 1.5.25 may record no workspace; the execution cwd then passes the same path checks.
        native_cwd = workspace(Path(cwd).as_uri() if uris is None or uris == [] else uris[0], cwd)
    except (KeyError, IndexError, TypeError, json.JSONDecodeError, sqlite3.Error) as error:
        raise ValueError('invalid native evidence schema') from error
    records, full_digest = _hydrate_truncated_inputs(transcript, records)
    inputs = [(i, row) for i, row in enumerate(records) if isinstance(row, dict) and row.get('source') == 'USER_EXPLICIT' and row.get('type') == 'USER_INPUT']
    if not inputs or request(inputs[0][1].get('content')) != original_prompt:
        raise ValueError('original native request mismatch')
    after = timestamp(since)
    if not reuse:
        if turn_prompt != original_prompt or timestamp(inputs[0][1].get('created_at')) < after:
            raise ValueError('initial native turn predates reservation or differs from request')
        turn_index = inputs[0][0]
    else:
        turns = [(i, row) for i, row in inputs[1:] if request(row.get('content')) == turn_prompt and timestamp(row.get('created_at')) >= after]
        if len(turns) != 1:
            raise ValueError('current native turn mismatch')
        turn_index = turns[0][0]
    result = {'session': session, 'cwd': native_cwd, 'records': records, 'turn_index': turn_index,
              'transcript_sha256': transcript_digest,
              'metadata_sha256': hashlib.sha256(evidence_bytes).hexdigest()}
    if full_digest is not None:
        result['transcript_full_sha256'] = full_digest
    return result


def completed(identity, since, model, effort):
    variant(model, effort)
    after = max(timestamp(since), timestamp(identity['records'][identity['turn_index']].get('created_at')))
    pairs = set()
    indexes = []
    for i, row in enumerate(identity['records']):
        if i <= identity['turn_index'] or not isinstance(row, dict):
            continue
        if row.get('source') == 'USER_EXPLICIT' and row.get('type') == 'USER_INPUT':
            break
        if row.get('source') != 'MODEL' or row.get('type') != 'PLANNER_RESPONSE':
            continue
        if timestamp(row.get('created_at')) <= after:
            continue
        if row.get('status') != 'DONE':
            raise ValueError('native model response is not complete')
        found = row.get('model')
        if found not in VARIANTS:
            raise ValueError('native response has unsupported model')
        pairs.add((found, VARIANTS[found]))
        indexes.append(i)
    if pairs != {(model, effort)}:
        raise ValueError('native completed model does not match the request')
    return {'model': model, 'effort': effort, 'response_indexes': indexes}
