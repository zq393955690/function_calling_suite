import tomllib
from pathlib import Path

import pytest
import yaml
from dify_plugin.core.entities.plugin.setup import PluginConfiguration

ROOT = Path(__file__).resolve().parents[1]


def load_yaml(relative_path: str):
    return yaml.safe_load((ROOT / relative_path).read_text(encoding="utf-8"))


def test_manifest_version_and_storage():
    manifest = load_yaml("manifest.yaml")
    assert manifest["version"] == "0.1.2"
    assert manifest["resource"]["permission"]["storage"] == {
        "enabled": True,
        "size": 1_073_741_824,
    }
    # meta.version is the manifest schema version, not the plugin version.
    assert manifest["meta"]["version"] == "0.0.2"


def test_manifest_parses_with_dify_sdk():
    manifest = load_yaml("manifest.yaml")
    config = PluginConfiguration.model_validate(manifest)
    assert config.version == "0.1.2"
    assert config.meta.version == "0.0.2"
    assert config.resource.permission.storage.size == 1_073_741_824


def test_pyproject_version():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert project["project"]["version"] == "0.1.2"


@pytest.mark.parametrize(
    "name",
    [
        "function_calling.yaml",
        "function_calling_full.yaml",
        "function_calling_off.yaml",
    ],
)
def test_strategy_parameter_limits(name):
    strategy = load_yaml(f"strategies/{name}")
    parameters = {parameter["name"]: parameter for parameter in strategy["parameters"]}
    assert parameters["history_turns"]["max"] == 100
    assert parameters["max_history_tokens_k"]["max"] == 512
