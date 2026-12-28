import os

import pytest

from worker.config import Settings

# Tests build their settings explicitly. A developer's `.env` or exported WORKER_* variables configure their
# own machine and must not change test results, so both are cut off here, at import time: some test
# modules build settings at module level, before any fixture runs.
Settings.model_config["env_file"] = None
for _name in [name for name in os.environ if name.upper().startswith(Settings.model_config["env_prefix"])]:
    del os.environ[_name]


@pytest.fixture
def settings() -> Settings:
    return Settings(
        server_url="http://server.test",
        key="worker-key-0123456789",
        heartbeat_s=60,
        vault_allow_insecure=True,
        vault_retry_delays_s=(0.01,),
    )
