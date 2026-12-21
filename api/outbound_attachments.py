"""Session-owned outbound files, using native MEDIA tokens and snapshot storage.

Only the emitting session's explicit ``<workspace>/artifacts`` export root is
eligible. URLs contain an opaque registration id, never an arbitrary file path.
Registration belongs to settled display messages (not model context).
"""
from __future__ import annotations

import os
from pathlib import Path
import re
import stat
import uuid

from api.helpers import split_media_token_ref
from api.media_snapshots import (
    capture_snapshot, codex_commentary_text, snapshot_path_for_digest,
    register_snapshot_export, snapshot_export_matches,
)
from api.shares import _open_share_file_nofollow, _share_dir_open_flags, _ShareMediaRefused

_MEDIA_RE = re.compile(r"MEDIA:([^\s\)\]]+)")
_MAX_BYTES = 50 * 1024 * 1024
# Deliberately narrow; unknown/active formats remain download-only octet streams.
_MIMES = {'.png': 'image/png', '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg',
          '.gif': 'image/gif', '.webp': 'image/webp', '.txt': 'text/plain',
          '.pdf': 'application/pdf', '.csv': 'text/csv', '.json': 'application/json',
          '.zip': 'application/zip'}
_DENIED = {'auth.json', 'config.yaml', 'config.yml', 'state.db', 'settings.json',
           'id_rsa', 'id_ed25519', 'credentials', 'credentials.json', 'vault',
           'vaults', 'secrets', 'sessions', 'memories', 'logs', 'backups'}


def _open_export(session, ref):
    """Open without following *any* symlink, including workspace ancestors."""
    if not isinstance(ref, str) or not ref or '\\' in ref or ':' in ref:
        raise ValueError('Not an export reference')
    workspace = Path(session.workspace)
    if not workspace.is_absolute():
        raise ValueError('No absolute session workspace')
    # Walk from the filesystem anchor, not a re-resolved symlink root.
    root = workspace / 'artifacts'
    target = Path(ref)
    if not target.is_absolute():
        target = workspace / target
    parts = target.relative_to(root).parts
    if not parts or any(p in {'', '.', '..'} or p.startswith('.') or
                        p.casefold() in _DENIED or p.casefold().endswith(('.pem', '.key', '.env'))
                        for p in parts):
        raise ValueError('Protected or non-export path')
    if not hasattr(os, 'O_NOFOLLOW') or os.open not in os.supports_dir_fd:
        raise ValueError('Safe no-follow export reads unavailable')
    fd = _open_share_file_nofollow(
        root, list(parts), _share_dir_open_flags(),
        os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, 'O_CLOEXEC', 0),
    )
    if fd is None:
        raise ValueError('Export unavailable')
    try:
        info = os.fstat(fd)
    except OSError:
        os.close(fd)
        raise
    if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_BYTES or info.st_nlink != 1:
        os.close(fd)
        raise ValueError('Not a bounded regular export')
    return fd, target, info


def annotate_outbound_attachments(session, *, previous_messages=None) -> int:
    """Freeze only new assistant exports; never rebind existing display history."""
    previous = [m for m in (previous_messages or []) if isinstance(m, dict)]
    previous_ids = {m['id'] for m in previous if type(m.get('id')) is int and m['id'] > 0}
    legacy = [m for m in previous if type(m.get('id')) is not int or m['id'] <= 0]
    count = 0
    for message in session.messages or []:
        if not isinstance(message, dict) or message.get('role') != 'assistant':
            continue
        if message.get('id') in previous_ids or any(
            old.get('role') == message.get('role') and old.get('content') == message.get('content')
            and codex_commentary_text(old) == codex_commentary_text(message) for old in legacy
        ):
            continue
        content = message.get('content')
        text = '\n'.join(p for p in (content if isinstance(content, str) else '',
                                     codex_commentary_text(message)) if p)
        items = message.get('_outbound_attachments')
        items = list(items) if isinstance(items, list) else []
        existing = {item.get('ref') for item in items if isinstance(item, dict)}
        rejections = list(message.get('_outbound_attachment_rejections') or [])
        for match in _MEDIA_RE.finditer(text):
            token = split_media_token_ref(text, match)
            if not token or token[0] in existing or token[0] in rejections:
                continue
            ref = token[0]
            if ref not in rejections:
                rejections.append(ref)
            fd = None
            try:
                fd, path, info = _open_export(session, ref)
                digest = capture_snapshot(path, source_fd=fd, max_file_bytes=_MAX_BYTES)
                blob = snapshot_path_for_digest(digest) if digest else None
                if blob is None:
                    continue
                name = re.sub(r'[^\w.\-]', '_', path.name)[:180] or 'attachment'
                item = {'id': uuid.uuid4().hex, 'ref': ref, 'name': name,
                              'mime': _MIMES.get(path.suffix.lower(), 'application/octet-stream'),
                              'size': blob.stat().st_size, 'digest': digest,
                              'session_id': session.session_id, 'profile': session.profile}
                if not register_snapshot_export(item):
                    continue
                items.append(item)
                existing.add(ref)
                count += 1
            except (OSError, ValueError, TypeError, AttributeError, _ShareMediaRefused):
                # Do not log rejected paths or expose local runtime details.
                continue
            finally:
                if fd is not None:
                    os.close(fd)
        if items:
            message['_outbound_attachments'] = items
        if rejections:
            message['_outbound_attachment_rejections'] = [ref for ref in rejections if ref not in existing]
    return count


def find_attachment(session, attachment_id):
    """An id grants nothing outside its exact owning session/profile."""
    if not re.fullmatch(r'[0-9a-f]{32}', attachment_id or ''):
        return None
    for message in session.messages or []:
        if not isinstance(message, dict) or message.get('role') != 'assistant':
            continue
        for item in message.get('_outbound_attachments') or []:
            if (isinstance(item, dict) and item.get('id') == attachment_id
                    and item.get('session_id') == session.session_id
                    and item.get('profile') == session.profile
                    and snapshot_export_matches(item)):
                return item
    return None
