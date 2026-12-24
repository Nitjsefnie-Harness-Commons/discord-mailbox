"""Recovery of an interrupted connector log migration from its journal."""
# The writer in storage.py supplies every attribute these methods use.
# pylint: disable=no-member
import os
from typing import Any


class _MigrationRecovery:
    """Migration recovery of the connector log writer."""

    def _recover_migration(self: Any) -> None:
        """Resume or roll back a prepared generation after an abrupt exit.

        The journal is fsynced before the first publish and contains a digest
        for every new slot.  A destination digest identifies a completed
        ``os.replace`` even when the process died before it could update any
        in-memory state; an uncompleted destination is filled from its staged
        temp.  No source is removed until every new slot is present, making the
        recovery idempotent and chronology-preserving.
        """
        journal = self._migration_manifest_path()
        if not journal.exists():
            # Without a durable journal there is no ownership proof for any
            # staged pathname. Never sweep similarly named user files from
            # the log directory.
            self._cleanup_journal_temp(journal, 'migrate')
            return
        superseded = journal.with_suffix('.superseded')

        manifest, root, log_name = self._journal_manifest(journal, 'migrate')
        if manifest.get('state') == 'preparing':
            # The intent journal was durable before any replacement.  A hard
            # exit in this phase leaves only the paths recorded in the
            # journal; discard them and leave every historical slot untouched.
            try:
                self._cleanup_preparing_temps(
                    manifest, root, 'migrate', log_name)
            except (ValueError, TypeError, ArithmeticError) as exc:
                raise RuntimeError(
                    f'cannot recover connector log journal {journal}: {exc}') from exc
            self._finish_migration_journal(journal, root)
            return
        try:
            raw_sources = manifest['sources']
            entries = manifest['destinations']
            if not isinstance(raw_sources, list) or not isinstance(entries, list):
                raise ValueError('connector log journal has invalid slot lists')
            slot_names = {log_name}
            slot_names.update(f'{log_name}.{index}'
                              for index in range(1, int(manifest['backup_count']) + 1))
            sources = []
            for raw_source in raw_sources:
                source = self._manifest_path(raw_source, root)
                if source.name != log_name and not self._backup_index(source.name, log_name):
                    raise ValueError('connector log journal contains an unsafe source')
                sources.append(source)
        except (KeyError, TypeError, ValueError, ArithmeticError) as exc:
            raise RuntimeError(
                f'cannot recover connector log journal {journal}: {exc}') from exc

        destinations = []
        for entry in entries:
            try:
                destination = self._manifest_path(entry['destination'], root)
                temporary = self._manifest_path(entry['temporary'], root)
                if destination.name not in slot_names:
                    raise ValueError('unsafe migration destination')
                self._validate_journal_temp(temporary, 'migrate', log_name)
                expected_size = int(entry['size'])
                expected_digest = str(entry['sha256'])
                before_identity = self._manifest_identity(
                    entry.get('before_identity'))
                before_entry_identity = self._manifest_identity(
                    entry.get('before_entry_identity'))
                temporary_identity = self._manifest_identity(
                    entry.get('temporary_identity'))
                temporary_entry_identity = self._manifest_identity(
                    entry.get('temporary_entry_identity'))
                before_size = int(entry.get('before_size', 0))
                before_digest = str(entry.get(
                    'before_sha256', self._sha256_bytes(b'')))
                before_present = bool(entry.get('before_present',
                                                before_identity is not None))
            except (KeyError, TypeError, ValueError, ArithmeticError) as exc:
                raise RuntimeError(
                    f'cannot recover connector log journal {journal}: bad destination') from exc
            destinations.append((destination, temporary, True, expected_size,
                                 expected_digest, bool(entry.get('in_place', False)),
                                 before_identity, before_entry_identity,
                                 temporary_identity, temporary_entry_identity,
                                 before_size, before_digest, before_present))

        try:
            self._validate_recovery_states(manifest, root, destinations, sources)
        except RuntimeError:
            if not superseded.exists():
                raise
            self._drop_journal(journal)  # another file's writer took the slots over; its temps stay
            return
        if (any(self._held_by_directory(destination) for destination, *_ in destinations) and
                self._published_nothing(destinations)):
            # Up to 0.45.0 a directory's slot was a destination no replace can take: the start migrates afresh without it.
            for _destination, temporary, *_, identity, entry_identity, _size, _digest, _present in destinations:
                self._unlink_if_identity(temporary, identity, entry_identity)
            self._finish_migration_journal(journal, root)
            return
        destination_paths = {destination for destination, *_ in destinations}
        for index, (destination, temporary, _present, expected_size, expected_digest,
                    in_place, _before_identity, _before_entry_identity,
                    temporary_identity, temporary_entry_identity, _before_size,
                    _before_digest, _before_present) in enumerate(destinations):
            complete = False
            if destination.is_file(follow_symlinks=False):
                complete = self._file_matches_state(
                    destination, expected_size, expected_digest)
            if complete:
                if temporary.exists():
                    self._read_staged_payload(
                        temporary, expected_size=expected_size,
                        expected_digest=expected_digest, expected_kind='migrate',
                        expected_slot=index, expected_destination=destination,
                        expected_nonce=manifest.get('transaction_nonce'))
                    self._unlink_if_identity(
                        temporary, temporary_identity, temporary_entry_identity)
                continue
            if not temporary.is_file():
                raise RuntimeError(
                    f'connector log migration generation is incomplete: '
                    f'{destination.name} has no staged replacement')
            if in_place:
                # The migration's contract, so a crash inside this copy recovers; marked before the remember, whose payload only the publish's finally forgets.
                if 'publish_state' not in entries[index]:
                    self._mark_destination_publishing(manifest, index, 'migrate')
                self._validate_and_remember_staged(
                    temporary, expected_size=expected_size,
                    expected_digest=expected_digest, expected_kind='migrate',
                    expected_slot=index, expected_destination=destination,
                    expected_nonce=manifest.get('transaction_nonce'))
                try:
                    self._publish_in_place(
                        destination, temporary, _before_identity,
                        _before_entry_identity, spare=max(_before_size, expected_size))
                finally:
                    self._forget_verified_staged(temporary)
            else:
                self._prepare_staged_for_replace(
                    temporary, expected_size, expected_digest,
                    expected_kind='migrate', expected_slot=index,
                    expected_destination=destination,
                    expected_nonce=manifest.get('transaction_nonce'))
                self._revalidate_destination(
                    destination, _before_identity, _before_entry_identity)
                self._revalidate_staged_for_replace(temporary)
                try:
                    os.replace(temporary, destination)
                finally:
                    self._forget_staged_for_replace(temporary)
            self._fsync_directory(root)

        # New slots are complete. It is now safe to discard every source that
        # is not itself one of those slots. Every path is authenticated by the
        # journal and constrained to the original target directory.
        self._validate_recovery_states(manifest, root, destinations, sources)
        for source in sources:
            if source in destination_paths:
                continue
            source_identity, source_entry_identity = (
                self._manifest_path_identity(manifest, source))
            self._unlink_if_identity(
                source, source_identity, source_entry_identity)
        for index, (destination, temporary, _present, expected_size,
                    expected_digest, _in_place, _before_identity,
                    _before_entry_identity, _temporary_identity,
                    _temporary_entry_identity, _before_size, _before_digest,
                    _before_present) in enumerate(destinations):
            if temporary.exists():
                self._read_staged_payload(
                    temporary, expected_size=expected_size,
                    expected_digest=expected_digest, expected_kind='migrate',
                    expected_slot=index, expected_destination=destination,
                    expected_nonce=manifest.get('transaction_nonce'))
                self._unlink_if_identity(
                    temporary, _temporary_identity,
                    _temporary_entry_identity)
        self._finish_migration_journal(journal, root)

    def _finish_migration_journal(self: Any, journal, root) -> None:
        """Remove a settled journal, then its marker."""
        journal.unlink()
        self._cleanup_journal_temp(journal, 'migrate')
        self._fsync_directory(root)
        self._fsync_directory(journal.parent)
        journal.with_suffix('.superseded').unlink(missing_ok=True)

    def _published_nothing(self: Any, destinations) -> bool:
        """Whether every slot still holds what the journal recorded there before its migration."""
        return all(self._slot_identity(destination) == (identity, entry_identity) and
                   (not present or self._file_matches_state(destination, size, digest))
                   for destination, *_, identity, entry_identity, _temporary, _temporary_entry, size, digest, present in destinations)

    def _validate_recovery_states(self: Any, manifest, root, destinations,
                                  sources=(), kind=None):
        """Validate every destructive journal pathname before touching it.

        A journal stable-path lock prevents concurrent writers, but it cannot
        prove that an unlocked pathname still names the inode observed before
        the crash.  Each v3 destination therefore accepts only its durable
        pre-publish identity or the staged inode identity after publish; each
        source accepts its pre-publish identity or an already-absent path.
        Anything else is a rebound and recovery fails closed.
        """
        if int(manifest.get('version', 2)) < 3:
            return
        entry_contract = manifest.get('identity_contract') == 'entry-v1'
        raw_states = manifest.get('path_states')
        if not isinstance(raw_states, list):
            raise RuntimeError('connector log journal has no pathname states')
        states = {}
        for raw in raw_states:
            if not isinstance(raw, dict):
                raise RuntimeError('connector log journal has invalid pathname state')
            try:
                path = self._manifest_path(raw['path'], root)
                identity = self._manifest_identity(raw.get('identity'))
                entry_identity = self._manifest_identity(
                    raw.get('entry_identity'))
                present = bool(raw.get('present', False))
                size = int(raw.get('size', 0))
                digest = str(raw.get('sha256', self._sha256_bytes(b'')))
            except (KeyError, TypeError, ValueError, ArithmeticError) as exc:
                raise RuntimeError(
                    'connector log journal has invalid pathname state') from exc
            states[path] = {
                'identity': identity, 'present': present,
                'entry_identity': entry_identity,
                'size': size, 'sha256': digest,
            }

        destination_paths = set()
        kind = kind or manifest.get('kind')
        transaction_nonce = manifest.get('transaction_nonce')
        for index, (destination, temporary, present, expected_size, expected_digest,
                    in_place, before_identity, before_entry_identity,
                    temporary_identity, temporary_entry_identity, before_size,
                    before_digest, before_present) in enumerate(destinations):
            destination_paths.add(destination)
            raw_entries = manifest.get('destinations', [])
            entry = (raw_entries[index] if isinstance(raw_entries, list) and
                     index < len(raw_entries) and
                     isinstance(raw_entries[index], dict) else {})
            state = states.get(destination)
            if state is None:
                raise RuntimeError(
                    f'connector log journal has no state for {destination}')
            if state['identity'] != before_identity:
                raise RuntimeError(
                    f'connector log journal pre-state mismatch for {destination}')
            current_identity = self._owner._identity_for(destination)
            current_entry_identity = self._owner._entry_identity(destination)
            publish_identity = self._manifest_identity(
                entry.get('publish_identity'))
            publish_entry_identity = self._manifest_identity(
                entry.get('publish_entry_identity'))
            allowed = {before_identity}
            if temporary_identity is not None:
                allowed.add(temporary_identity)
            allowed_entries = {before_entry_identity}
            if temporary_entry_identity is not None:
                allowed_entries.add(temporary_entry_identity)
            authenticated_post_delete = (
                not present and before_present and
                entry.get('publish_state') == 'publishing' and
                publish_identity == before_identity and
                publish_identity is not None and
                publish_entry_identity == before_entry_identity and
                current_identity is None and current_entry_identity is None)
            if authenticated_post_delete:
                allowed.add(None)
                allowed_entries.add(None)
            if (current_identity not in allowed or
                    (entry_contract and
                     current_entry_identity not in allowed_entries)):
                raise RuntimeError(
                    f'connector log journal destination was rebound: {destination}')
            if current_identity == temporary_identity and temporary_identity is not None:
                if not self._file_matches_state(
                        destination, expected_size, expected_digest):
                    raise RuntimeError(
                        f'connector log journal destination content changed: {destination}')
            elif current_identity == before_identity:
                if before_identity is None:
                    if destination.exists():
                        raise RuntimeError(
                            f'connector log journal absent destination was rebound: {destination}')
                elif destination.is_file(follow_symlinks=before_present):
                    pre_matches = self._file_matches_state(
                        destination, before_size, before_digest)
                    post_matches = self._file_matches_state(
                        destination, expected_size, expected_digest)
                    publish_identity = self._manifest_identity(
                        entry.get('publish_identity'))
                    publish_entry_identity = self._manifest_identity(
                        entry.get('publish_entry_identity'))
                    interrupted_in_place = (
                        in_place and entry.get('publish_state') == 'publishing' and
                        publish_identity == before_identity and
                        publish_identity is not None and
                        (not entry_contract or
                         publish_entry_identity == before_entry_identity) and
                        temporary is not None and temporary.is_file())
                    if not pre_matches and not (post_matches or interrupted_in_place):
                        raise RuntimeError(
                            f'connector log journal destination content changed: {destination}')
                elif before_present:
                    raise RuntimeError(
                        f'connector log journal destination disappeared: {destination}')

            if temporary is not None and temporary.exists():
                temp_identity = self._owner._identity_for(temporary)
                if (temporary_identity is not None and
                        temp_identity != temporary_identity):
                    raise RuntimeError(
                        f'connector log journal temp was rebound: {temporary}')
                temp_entry_identity = self._owner._entry_identity(temporary)
                if (entry_contract and temporary_entry_identity is not None and
                        temp_entry_identity != temporary_entry_identity):
                    raise RuntimeError(
                        f'connector log journal temp entry was rebound: {temporary}')
                self._read_staged_payload(
                    temporary, expected_size=expected_size,
                    expected_digest=expected_digest, expected_kind=kind,
                    expected_slot=index, expected_destination=destination,
                    expected_nonce=transaction_nonce)

        for source in sources:
            if source in destination_paths:
                continue
            state = states.get(source)
            if state is None:
                raise RuntimeError(
                    f'connector log journal has no state for {source}')
            current_identity = self._owner._identity_for(source)
            if current_identity not in (state['identity'], None):
                raise RuntimeError(
                    f'connector log journal source was rebound: {source}')
            current_entry_identity = self._owner._entry_identity(source)
            if (entry_contract and current_entry_identity not in
                    (state['entry_identity'], None)):
                raise RuntimeError(
                    f'connector log journal source entry was rebound: {source}')
            if state['present'] and current_identity == state['identity'] and current_identity is not None:
                if not self._file_matches_state(
                        source, state['size'], state['sha256']):
                    raise RuntimeError(
                        f'connector log journal source content changed: {source}')
