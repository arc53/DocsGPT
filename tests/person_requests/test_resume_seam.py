"""The Celery task the answer side enqueues and the engine side fills."""

import pytest


@pytest.mark.unit
def test_the_resume_task_is_registered_on_the_default_queue():
    from docsgpt.api.user.tasks import resume_workflow_run
    from docsgpt.celeryconfig import task_routes

    assert resume_workflow_run.name == "docsgpt.api.user.tasks.resume_workflow_run"
    assert resume_workflow_run.name not in task_routes
    assert resume_workflow_run.max_retries == 0


@pytest.mark.unit
def test_the_expiry_sweep_calls_the_service_and_counts():
    from unittest.mock import patch

    from docsgpt.api.user.tasks import expire_person_requests

    with patch(
        "docsgpt.person_requests.service.expire_overdue_requests", return_value=[{"id": "a"}, {"id": "b"}]
    ), patch("docsgpt.person_requests.tool_resume.reap_pauses", return_value=[]), patch(
        "docsgpt.person_requests.service.reenqueue_missed_resumes", return_value=[]
    ), patch(
        "docsgpt.person_requests.resume.end_runs_without_request", return_value=[]
    ), patch(
        "docsgpt.person_requests.service.purge_closed_requests", return_value=0
    ):
        assert expire_person_requests.run() == {"expired": 2, "reenqueued": 0}


@pytest.mark.unit
def test_the_expiry_sweep_never_crashes_the_beat():
    from unittest.mock import patch

    from docsgpt.api.user.tasks import expire_person_requests

    with patch(
        "docsgpt.person_requests.service.expire_overdue_requests", side_effect=RuntimeError("db down")
    ), patch("docsgpt.person_requests.tool_resume.reap_pauses", return_value=[]), patch(
        "docsgpt.person_requests.service.reenqueue_missed_resumes", return_value=[]
    ), patch(
        "docsgpt.person_requests.resume.end_runs_without_request", return_value=[]
    ), patch(
        "docsgpt.person_requests.service.purge_closed_requests", return_value=0
    ):
        assert expire_person_requests.run() == {"expired": 0, "reenqueued": 0, "error": True}
    assert expire_person_requests.max_retries == 0
