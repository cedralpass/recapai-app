"""Background jobs that belong to a user: queue them with an owner, and look them up by owner.

Job IDs are not secret, so knowing one must never be enough to see the job.
"""

from flask import current_app


def enqueue_for_user(user_id, task, *args, queue=None, **options):
    """Queue `task` and record `user_id` as the job's owner; returns the RQ job.

    `args` and `options` go to RQ's Queue.enqueue unchanged (description, job_timeout, kwargs, ...).
    Pass `queue` outside a request, where there may be no current_app.
    """
    queue = queue or current_app.task_queue
    return queue.enqueue(task, *args, meta={"user_id": user_id}, **options)


def get_user_job(user_id, job_id, task=None):
    """The job if it exists and belongs to the user (and runs `task`, when given), else None.

    Callers answer 404 for None, so a stranger's job looks the same as one that doesn't exist.
    Jobs without an owner (system jobs, or ones queued before owners were recorded) are nobody's.
    """
    job = current_app.task_queue.fetch_job(job_id)
    if job is None or job.meta.get("user_id") != user_id:
        return None
    if task is not None and job.func_name != task:
        return None
    return job


def job_status_value(job):
    """RQ job status as a plain string ("queued", "finished", …).

    JobStatus is a str Enum, so str(status) gives "JobStatus.FINISHED"; the pollers compare
    against the bare value.
    """
    status = job.get_status(refresh=True)
    return getattr(status, "value", status)


def suggestions_key(kind, user_id, job_id):
    """Redis key for a job's category suggestions; `kind` is "organize" or "splits"."""
    return f"taxonomy:{kind}:{user_id}:{job_id}"
