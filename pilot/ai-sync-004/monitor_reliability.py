"""Monitoring reliability primitives (stdlib only, no network).

Self-attack fixes over the first local draft (2026-12-26):
- Failure fingerprint includes the concrete cause (http_404 vs http_429 vs
  timeout, and the validation error list), so a different failure is never
  suppressed as a duplicate notification.
- Commit pinning is enforced: process() requires expected_commit and a
  snapshot for any other commit is an integrity_error, never last_good.
- last_good is deep-copied in and out; caller mutation cannot corrupt it.
- All inputs are type-checked before use; malformed types return a
  structured error instead of raising.
- Empty entries are rejected by default so an empty tree cannot overwrite
  last_good. Path segments '.', '' (from '//' or a trailing '/') and
  backslashes are rejected. Entry order does not affect changed/unchanged.

Known limitation: de-duplication state is in-process only. It does not cover
the same event being handled by both a manual check and a scheduled check;
that needs a persistent claim/watermark (P1/P2).
"""
import copy
import hashlib
import json
import re
from dataclasses import dataclass

SHA_RE = re.compile(r'^[0-9a-f]{40}$')
STATUSES = {'access_error', 'parse_error', 'integrity_error', 'unchanged', 'changed'}


@dataclass
class Diagnostic:
    stage: str
    error_class: str
    detail: str
    timestamp: str
    ref: str
    commit: str
    errors: list
    fingerprint: str

    def to_dict(self):
        return copy.deepcopy(self.__dict__)


def fingerprint(data):
    return hashlib.sha256(
        json.dumps(data, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


def classify_transport(status_code, body, expected='json'):
    """Return (kind, parsed, detail). kind is 'ok' or an error status."""
    if status_code is None:
        return 'access_error', None, 'timeout_or_no_response'
    if isinstance(status_code, bool) or not isinstance(status_code, int):
        return 'access_error', None, 'bad_status_code_type'
    if status_code != 200:
        return 'access_error', None, 'http_%d' % status_code
    if expected == 'json':
        if isinstance(body, (str, bytes)):
            text = body.decode('utf-8', 'replace') if isinstance(body, bytes) else body
            if text.lstrip().startswith('#'):
                return 'parse_error', None, 'markdown_instead_of_json'
            try:
                return 'ok', json.loads(text), ''
            except Exception:
                return 'parse_error', None, 'invalid_json'
        if isinstance(body, dict):
            return 'ok', body, ''
        return 'parse_error', None, 'bad_body_type'
    return 'ok', body, ''


def validate_snapshot(snapshot, expected_commit=None, allow_empty_entries=False):
    errors = []
    if not isinstance(snapshot, dict):
        return ['snapshot_not_dict']
    try:
        json.dumps(snapshot)
    except (TypeError, ValueError):
        errors.append('snapshot_not_json_serializable')
    if snapshot.get('truncated') is not False:
        errors.append('truncated_or_unknown')
    commit = snapshot.get('commit')
    if not isinstance(commit, str) or not SHA_RE.match(commit):
        errors.append('bad_commit_sha')
    elif expected_commit is not None and commit != expected_commit:
        errors.append('commit_mismatch')
    entries = snapshot.get('entries')
    if not isinstance(entries, list):
        errors.append('entries_not_list')
        return errors
    if not entries and not allow_empty_entries:
        errors.append('entries_empty')
    seen = set()
    for e in entries:
        if not isinstance(e, dict):
            errors.append('entry_not_dict')
            continue
        p = e.get('path')
        sha = e.get('sha')
        if (not isinstance(p, str) or not p or p.startswith('/')
                or '\\' in p or any(seg in ('', '.', '..') for seg in p.split('/'))):
            errors.append('bad_path')
        elif p in seen:
            errors.append('duplicate_path')
        else:
            seen.add(p)
        if not isinstance(sha, str) or not SHA_RE.match(sha):
            errors.append('bad_sha')
    return errors


def _canonical(snapshot):
    canon = copy.deepcopy(snapshot)
    canon['entries'] = sorted(canon['entries'], key=lambda e: e['path'])
    return canon


class Monitor:
    def __init__(self, allow_empty_entries=False):
        self.last_good = None
        self.last_failure_fingerprint = None
        self.failure_count = 0
        self.allow_empty_entries = allow_empty_entries

    def process(self, status_code, body, timestamp, expected_commit,
                ref='sandbox-v07', expected='json'):
        if not isinstance(timestamp, str) or not isinstance(ref, str):
            return self._fail('integrity_error', 'input', 'bad_timestamp_or_ref_type',
                              str(timestamp), str(ref), '', ['bad_timestamp_or_ref_type'])
        if not isinstance(expected_commit, str) or not SHA_RE.match(expected_commit):
            return self._fail('integrity_error', 'input', 'bad_expected_commit',
                              timestamp, ref, '', ['bad_expected_commit'])
        kind, parsed, detail = classify_transport(status_code, body, expected)
        if kind != 'ok':
            return self._fail(kind, 'transport', detail, timestamp, ref, '', [detail])
        errors = validate_snapshot(parsed, expected_commit, self.allow_empty_entries)
        if errors:
            commit = parsed.get('commit', '') if isinstance(parsed, dict) else ''
            return self._fail('integrity_error', 'validate', 'snapshot_invalid',
                              timestamp, ref,
                              commit if isinstance(commit, str) else '', errors)
        recovered = self.last_failure_fingerprint is not None
        self.last_failure_fingerprint = None
        self.failure_count = 0
        canon = _canonical(parsed)
        if self.last_good is not None and fingerprint(canon) == fingerprint(self.last_good):
            status = 'unchanged'
        else:
            status = 'changed'
        self.last_good = canon
        return {'status': status, 'recovered': recovered,
                'duplicate_notification': False, 'diagnostic': None,
                'snapshot': copy.deepcopy(canon)}

    def _fail(self, status, stage, detail, timestamp, ref, commit, errors):
        fp = fingerprint({'status': status, 'stage': stage, 'detail': detail,
                          'ref': ref, 'commit': commit, 'errors': sorted(errors)})
        duplicate = (fp == self.last_failure_fingerprint)
        self.last_failure_fingerprint = fp
        self.failure_count += 1
        diag = Diagnostic(stage, status, detail, timestamp, ref, commit,
                          list(errors), fp)
        return {'status': status, 'recovered': False,
                'duplicate_notification': duplicate,
                'diagnostic': diag.to_dict(),
                'snapshot': copy.deepcopy(self.last_good)}
