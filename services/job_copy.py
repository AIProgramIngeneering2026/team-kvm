"""Copies of Jobs with JSON-compatible result and error."""

from core.job import Job


def json_error(error: object) -> object:
    """The Dispatcher may store a ``ToolError``; turn it into a dictionary."""
    to_dict = getattr(error, "to_dict", None)
    return to_dict() if callable(to_dict) else error


def copy_job(job: Job) -> Job:
    """Independent copy of ``job``, safe to hand to a repository or a thread."""
    return Job.restore(
        id=job.id,
        operation=job.operation,
        document_ref=job.document_ref,
        filename=job.filename,
        media_type=job.media_type,
        options=job.options,
        status=job.status,
        result=job.result,
        error=json_error(job.error),
        created_at=job.created_at,
        updated_at=job.updated_at,
        history=job.history,
    )
