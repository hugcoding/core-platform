"""Independent filename requests. No filesystem access in the dashboard."""
from pathlib import PurePosixPath
from uuid import UUID

from core.organization.filename_normalization import normalize_proposed_filename


def destination(source, value):
    path = PurePosixPath(source)
    if (str(path) != source or '..' in path.parts or len(path.parts) < 6
            or path.parts[:4] != ('/', 'volume1', 'data', 'Persoonlijk')
            or path.parts[4] not in ('Actief', 'Inactief')):
        raise ValueError("Alleen binnen Persoonlijk/Actief of Inactief.")
    if not isinstance(value, str) or len(value) > 255 or '/' in value or '\\' in value:
        raise ValueError("Vul alleen de bestandsnaam in, zonder map.")
    name = normalize_proposed_filename(value, current_filename=path.name)["normalized"]
    if len(name.encode()) > 255 or name.casefold() == path.name.casefold() or name.startswith('~$'):
        raise ValueError("Kies een andere geldige bestandsnaam.")
    return path.with_name(name)


BUSY = """
SELECT 1 FROM public.controlled_execution_batch_items i
JOIN public.v_controlled_execution_batch_progress b ON b.id=i.batch_id
WHERE i.file_id=%s AND b.batch_status IN ('approved','queued','started','paused','rollback_pending')
UNION ALL
SELECT 1 FROM public.v_active_document_lifecycle_nominations
WHERE file_id=%s AND nomination_type='deletion'
"""


def request_name(conn, payload, query, reviewer):
    action = payload.get("action")
    if action not in ("preview", "save", "rename"):
        raise ValueError("Ongeldige actie.")
    file_id = int(payload["file_id"])
    path = payload["source_path"]
    target = destination(path, payload["filename"])
    # Serialize concurrent submissions, including a retry after a lost response.
    rows = query(conn, """
        SELECT f.path, f.content_sha256, f.filesystem_device, f.inode,
               coalesce(l.current_path,f.path) AS location
        FROM public.files f
        LEFT JOIN public.v_workset_current_physical_location l ON l.file_id=f.id
        WHERE f.id=%s AND f.deleted_at IS NULL
          AND EXISTS (SELECT 1 FROM public.v_active_document_workset w WHERE w.file_id=f.id)
        FOR UPDATE OF f
    """, (file_id,))
    if not rows:
        raise ValueError("Document niet meer in Werkset.")
    row = rows[0]
    key = str(UUID(payload["idempotency_key"]))
    previous = query(conn, """
        SELECT file_id,source_path,filename,action,status FROM public.v_workset_filename_requests
        WHERE id=%s
    """, (key,))
    if previous:
        old = previous[0]
        if (old["file_id"],old["source_path"],old["filename"],old["action"]) != (file_id,path,target.name,action):
            raise ValueError("Deze aanvraag is al gebruikt.")
        return {"status":old["status"], "filename":target.name, "id":key}
    if (row["path"] != path or row["location"] != path or not row["content_sha256"]
            or row["content_sha256"] != payload["content_sha256"]
            or row["filesystem_device"] is None or row["inode"] is None):
        raise ValueError("Bron gewijzigd of onvolledig. Vernieuw Werkset.")
    if query(conn, "SELECT 1 FROM public.v_workset_filename_requests WHERE file_id=%s AND status='queued'", (file_id,)):
        raise ValueError("Er staat al een hernoeming klaar.")
    if action != "save":
        if query(conn, BUSY, (file_id, file_id)):
            raise ValueError("Document zit in een uitvoeringsbatch of verwijderreview.")
        if query(conn, "SELECT 1 FROM public.files WHERE lower(path)=lower(%s)", (str(target),)):
            raise ValueError("Deze naam is al in gebruik.")
    if action == "preview":
        return {"status":"preview", "filename":target.name}
    if action == "rename" and payload.get("confirmed_name") != target.name:
        raise ValueError("Bevestig eerst de definitieve naam.")
    with conn.cursor() as cur:
        cur.execute("""
            INSERT INTO public.workset_filename_requests
            (id,file_id,action,source_path,content_sha256,filesystem_device,inode,requested_name,filename,reviewer)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
        """, (key, file_id, action, path, row["content_sha256"], row["filesystem_device"],
              row["inode"], payload["filename"], target.name, reviewer))
    return {"id":key, "filename":target.name, "status":"saved" if action=="save" else "queued"}
