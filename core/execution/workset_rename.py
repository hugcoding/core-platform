"""Single-directory rename. A durable request precedes the filesystem operation."""
import ctypes
import errno
import hashlib
import os
import platform
import stat
from pathlib import Path, PurePosixPath

from core.organization.workset_filename import BUSY, destination


def no_replace(source, target, directory):
    if os.name == 'nt':  # Windows rename already fails if destination exists.
        os.rename(source, target)
        return
    libc = ctypes.CDLL(None, use_errno=True)
    args = (directory, os.fsencode(source.name), directory, os.fsencode(target.name), 1)
    if hasattr(libc, 'renameat2'):
        result = libc.renameat2(*args)
    else:  # Older musl lacks the wrapper. Never fall back to overwriting rename().
        number = {'x86_64': 316, 'aarch64': 276}.get(platform.machine())
        if platform.system() != 'Linux' or not number:
            raise OSError(errno.ENOTSUP, "renameat2 unavailable")
        result = libc.syscall(ctypes.c_long(number), *args)
    if result:
        raise OSError(ctypes.get_errno(), "renameat2")


def rename_verified(source, target, job):
    if source.parent != target.parent or source.parent.resolve(strict=True) != source.parent:
        raise ValueError("unsafe_directory")
    directory = None
    if os.name != 'nt':
        directory = os.open('/', os.O_DIRECTORY)
    try:
        if directory is not None:
            for part in source.parent.parts[1:]:
                child = os.open(part, os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
                os.close(directory)
                directory = child
        def info(path):
            return os.stat(path.name if directory is not None else path, dir_fd=directory, follow_symlinks=False)

        try:
            before = info(source)
            current = source
        except FileNotFoundError:
            # Crash after rename but before the database transaction committed.
            before = info(target)
            current = target
        if (not stat.S_ISREG(before.st_mode) or before.st_nlink != 1
                or (before.st_dev, before.st_ino) != (job['filesystem_device'], job['inode'])):
            raise ValueError("source_changed")
        fd = os.open(current.name if directory is not None else current,
                     os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_BINARY', 0)
                     | getattr(os, 'O_NONBLOCK', 0), dir_fd=directory)
        with os.fdopen(fd, 'rb') as handle:
            if not os.path.samestat(before, os.fstat(fd)):
                raise ValueError("source_changed")
            if hashlib.file_digest(handle, 'sha256').hexdigest() != job['content_sha256']:
                raise ValueError("source_changed")
        if current == target:
            return 'recovered'
        if any(name.casefold() == target.name.casefold()
               for name in os.listdir(directory if directory is not None else source.parent)):
            raise FileExistsError("conflict")
        now = info(source)
        if not os.path.samestat(before, now) or before.st_ctime_ns != now.st_ctime_ns:
            raise ValueError("source_changed")
        no_replace(source, target, directory)
        return 'renamed'
    finally:
        if directory is not None:
            os.close(directory)


def process_rename(conn):
    import xxhash
    with conn.cursor() as cur:
        cur.execute("SELECT pg_try_advisory_xact_lock(118202609) AS locked")
        if not cur.fetchone()['locked']:
            return False
        cur.execute("""SELECT q.* FROM public.v_workset_filename_requests q
                       WHERE q.status='queued' ORDER BY q.created_at,q.id LIMIT 1""")
        job = cur.fetchone()
        if not job:
            return False
        file_id = job['file_id']
        cur.execute("""SELECT f.path,f.content_sha256,f.deleted_at,f.filesystem_device,f.inode,
                              coalesce(l.current_path,f.path) AS location
                       FROM public.files f LEFT JOIN public.v_workset_current_physical_location l ON l.file_id=f.id
                       WHERE f.id=%s FOR UPDATE OF f""", (file_id,))
        row = cur.fetchone()
        source = PurePosixPath(job['source_path'])
        cur.execute('SAVEPOINT before_filename')
        try:
            target = destination(job['source_path'], job['requested_name'])
            if (job['filename'] != target.name or row['deleted_at'] or row['path'] not in (str(source),str(target))
                    or row['location'] not in (str(source), str(target))
                    or any(row[k] != job[k] for k in ('content_sha256','filesystem_device','inode'))):
                raise ValueError('source_changed')
            cur.execute(BUSY, (file_id,file_id))
            if cur.fetchone():
                raise ValueError('busy')
            cur.execute("""SELECT 1 FROM public.files WHERE id<>%s
                           AND lower(path)=lower(%s)""", (file_id,str(target)))
            if cur.fetchone():
                raise FileExistsError("conflict")
            if row['path'] == str(target) and os.path.lexists(source):
                raise ValueError('source_changed')
            # Reserve the unique path before the watcher can observe the rename.
            # Other sessions only see the change after verified filesystem success.
            if row['path'] != str(target):
                cur.execute("""UPDATE public.files SET path=%s,filename=%s,hash_path=%s,
                               last_mutation_type='RENAMED',updated_at=clock_timestamp() WHERE id=%s""",
                            (str(target),target.name,xxhash.xxh64(str(target)).hexdigest(),file_id))
            reason = rename_verified(Path(source), Path(target), job)
        except (ValueError, OSError) as exc:
            cur.execute('ROLLBACK TO SAVEPOINT before_filename')
            status = 'blocked'
            reason = ('conflict' if isinstance(exc, FileExistsError) else
                      'busy' if str(exc) == 'busy' else
                      'filesystem' if isinstance(exc, OSError) else 'source_changed')
        else:
            status = 'completed'
            if row['path'] != str(target):
                cur.execute("""INSERT INTO public.file_events
                    (file_id,event_type,source,old_path,new_path,reason,signals)
                    VALUES (%s,'RENAMED','controlled_execution_worker',%s,%s,'workset_filename',
                            jsonb_build_object('request_id',%s::text))""",
                            (file_id,str(source),str(target),str(job['id'])))
        cur.execute("""INSERT INTO public.workset_filename_results(request_id,status,reason)
                       VALUES (%s,%s,%s)""", (str(job['id']),status,reason))
    conn.commit()
    return True
