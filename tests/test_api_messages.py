from api import _job_event


def test_job_event_does_not_lose_protocol_status():
    message = _job_event(
        "all_done",
        {"job_id": "job-1", "status": "completed", "success": 8},
        m3u_filename="",
    )

    assert message["status"] == "all_done"
    assert message["job_status"] == "completed"
    assert message["job_id"] == "job-1"
    assert message["success"] == 8
