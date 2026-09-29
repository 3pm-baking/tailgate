"""Config schema tests — versioning, defaults, YAML loading."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from tailgate.config import SCHEMA_VERSION, ConfigError, load_config


class TestLoadConfig:
    def test_defaults(self) -> None:
        cfg = load_config()
        assert cfg.schema_version == SCHEMA_VERSION
        assert cfg.server.rate_limit.requests_per_minute == 30
        assert cfg.rails.square.enabled is True
        assert cfg.rails.cash.enabled is False  # the ghost rule: off by default
        assert cfg.cancellation.deadline == "at_cutoff"
        assert cfg.newsletter.default_checked is False
        assert cfg.rails.square.tax_percent is None  # no tax unless configured
        assert cfg.rails.square.tax_name == "Sales Tax"

    def test_tax_percent_parses(self) -> None:
        cfg = load_config(
            data={
                "schema_version": 1,
                "rails": {"square": {"tax_percent": 2.0, "tax_name": "NC Sales Tax"}},
            }
        )
        assert cfg.rails.square.tax_percent == 2.0
        assert cfg.rails.square.tax_name == "NC Sales Tax"

    def test_tax_percent_rejects_non_numeric(self) -> None:
        with pytest.raises((ValidationError, ConfigError)):
            load_config(data={"schema_version": 1, "rails": {"square": {"tax_percent": "two"}}})

    def test_roundtrip_yaml(self, tmp_path: Path) -> None:
        data = {
            "schema_version": 1,
            "server": {"db_path": "x.db", "publish_window_days": 10},
            "rails": {"square": {"enabled": True, "access_token": "tok", "location_id": "L1"}},
        }
        path = tmp_path / "tailgate.yaml"
        path.write_text(yaml.safe_dump(data))
        cfg = load_config(path)
        assert cfg.server.db_path == "x.db"
        assert cfg.server.publish_window_days == 10
        assert cfg.rails.square.access_token == "tok"

    def test_unknown_schema_version_fails_loudly(self) -> None:
        with pytest.raises(ConfigError, match="schema_version 99"):
            load_config(data={"schema_version": 99})

    def test_missing_version_assumes_current(self) -> None:
        cfg = load_config(data={})
        assert cfg.schema_version == SCHEMA_VERSION

    def test_invalid_field_rejected(self) -> None:
        with pytest.raises((ValidationError, ConfigError)):
            load_config(
                data={
                    "schema_version": 1,
                    "server": {"rate_limit": {"requests_per_minute": "lots"}},
                }
            )


class TestRuntimeOverlay:
    """The env overlay must deep-merge — siblings in the YAML survive."""

    def test_overlay_preserves_yaml_siblings(self, tmp_path) -> None:
        """Regression: the env overlay must deep-merge, not replace sections.

        The shallow merge wiped environment/api_version from the Square rail,
        silently flipping the deployment to production defaults.
        """
        import os

        from tailgate.main import load_runtime_config

        data = {
            "schema_version": 1,
            "server": {"db_path": "x.db", "admin": {"password": "yaml-pw"}},
            "rails": {
                "square": {
                    "enabled": True,
                    "environment": "sandbox",
                    "api_version": "2026-08-19",
                }
            },
        }
        path = tmp_path / "tailgate.yaml"
        path.write_text(yaml.safe_dump(data))

        os.environ["SQUARE_ACCESS_TOKEN"] = "env-token"
        os.environ["TAILGATE_ADMIN_PASSWORD"] = "env-pw"
        try:
            cfg = load_runtime_config(path)
            # overlay applied
            assert cfg.rails.square.access_token == "env-token"
            assert cfg.server.admin.password == "env-pw"
            # YAML siblings survive the merge
            assert cfg.rails.square.environment == "sandbox"
            assert cfg.rails.square.api_version == "2026-08-19"
        finally:
            del os.environ["SQUARE_ACCESS_TOKEN"]
            del os.environ["TAILGATE_ADMIN_PASSWORD"]
