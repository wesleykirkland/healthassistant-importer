from __future__ import annotations

import pytest

from ha_importer.config import Settings, Source

SOURCE = Source("endo", "Example Endocrinology")


@pytest.fixture
def settings() -> Settings:
    return Settings(
        ha_url="http://health.example.test",
        timezone="America/New_York",
        sources=(SOURCE, Source("uploads", "Uploaded documents")),
        allowed_hosts=("localhost",),
    )


@pytest.fixture
def source() -> Source:
    return SOURCE
