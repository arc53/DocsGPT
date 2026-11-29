"""The Celery task the answer side enqueues and the engine side fills."""

import pytest


@pytest.mark.unit
def test_the_resume_task_is_registered_on_the_default_queue():
    from docsgpt.api.user.tasks import resume_workflow_run
    from docsgpt.celeryconfig import task_routes

    assert resume_workflow_run.name == "docsgpt.api.user.tasks.resume_workflow_run"
    assert resume_workflow_run.name not in task_routes
    assert resume_workflow_run.max_retries == 0
