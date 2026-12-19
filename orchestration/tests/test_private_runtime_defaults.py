"""Pin deployment defaults separately from the portable runner tests."""


def test_private_worker_and_state_directory_contract():
    from orchestration import hw_permit as hwp
    from orchestration import state_paths

    assert hwp.WORKER_UNIT == "/system.slice/orca-worker.service"
    assert state_paths.STATE_DIR_NAME == "hollywool-agents"
