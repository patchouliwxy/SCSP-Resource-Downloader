"""Incremental catalog diffing between consecutive SCSP versions."""
from __future__ import annotations

from datetime import datetime, timezone


def _entry_fingerprint(entry):
    return (entry.get('file', ''), entry.get('size', 0), entry.get('checksum', 0))


def compute_diff(prior, current, previous_diff=None):
    """Compare prior and current indexes; suppress 0-to-full initial builds."""
    to_gv = current.get('game_version', '')
    to_rv = current.get('resource_version', '')
    now = datetime.now(timezone.utc).isoformat()

    if not prior or not prior.get('entries') or prior.get('source_kind') == 'empty':
        return {
            'schema': 1,
            'available': False,
            'reason': 'initial_full_index',
            'from_game_version': '',
            'from_resource_version': '',
            'to_game_version': to_gv,
            'to_resource_version': to_rv,
            'generated_at': now,
            'counts': {'added': 0, 'updated': 0, 'removed': 0},
            'added_ids': [],
            'updated_ids': [],
            'removed': [],
        }

    from_gv = prior.get('game_version', '')
    from_rv = prior.get('resource_version', '')
    old_by_id = {e['id']: e for e in prior['entries']}
    new_by_id = {e['id']: e for e in current.get('entries', [])}

    added_ids = sorted(eid for eid in new_by_id if eid not in old_by_id)
    updated_ids = sorted(
        eid for eid, entry in new_by_id.items()
        if eid in old_by_id and _entry_fingerprint(entry) != _entry_fingerprint(old_by_id[eid])
    )
    removed = [
        {
            'id': eid,
            'name': old_by_id[eid].get('name', eid),
            'type': old_by_id[eid].get('type', ''),
            'size': old_by_id[eid].get('size', 0),
        }
        for eid in sorted(old_by_id)
        if eid not in new_by_id
    ]

    if not added_ids and not updated_ids and not removed:
        if (
            previous_diff
            and previous_diff.get('available')
            and (previous_diff.get('to_game_version'), previous_diff.get('to_resource_version')) == (to_gv, to_rv)
        ):
            return previous_diff
        return {
            'schema': 1,
            'available': False,
            'reason': 'no_changes',
            'from_game_version': from_gv,
            'from_resource_version': from_rv,
            'to_game_version': to_gv,
            'to_resource_version': to_rv,
            'generated_at': now,
            'counts': {'added': 0, 'updated': 0, 'removed': 0},
            'added_ids': [],
            'updated_ids': [],
            'removed': [],
        }

    return {
        'schema': 1,
        'available': True,
        'reason': 'incremental_update',
        'from_game_version': from_gv,
        'from_resource_version': from_rv,
        'to_game_version': to_gv,
        'to_resource_version': to_rv,
        'generated_at': now,
        'counts': {
            'added': len(added_ids),
            'updated': len(updated_ids),
            'removed': len(removed),
        },
        'added_ids': added_ids,
        'updated_ids': updated_ids,
        'removed': removed,
    }
