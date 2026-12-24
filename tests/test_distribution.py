from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from app.core.settings import Settings
from lp import build

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("address", ["127.0.0.1", "192.168.1.30", "0.0.0.0"])
def test_host_selects_native_and_published_interface(address, monkeypatch):
    monkeypatch.setenv("HOST", address)
    monkeypatch.setenv("PORT", "8082")
    settings = Settings(_env_file=None)
    assert settings.host == address and settings.port == 8082
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    app = compose["services"]["app"]
    assert app["environment"]["HOST"] == "0.0.0.0"
    mapping = app["ports"][0]
    assert mapping == "${HOST:-127.0.0.1}:${PORT:-8000}:${PORT:-8000}"
    assert app["environment"]["PORT"] == "${PORT:-8000}"


def test_public_site_build_contains_only_published_files(tmp_path, monkeypatch):
    for name, data in build.collect().items():
        target = tmp_path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    monkeypatch.setattr(build, "ROOT", tmp_path)
    (tmp_path / "assets/private.txt").write_text("synthetic")
    build.build()
    output = tmp_path / "out"
    files = {path.relative_to(output).as_posix() for path in output.rglob("*") if path.is_file()}
    assert {"index.html", "en/index.html", "api/search.json", "docs/index.html"} <= files
    assert files == build.collect().keys()
    homepage = output / "index.html"
    original = homepage.read_bytes()
    (tmp_path / "index.html").write_text('<a href="missing/">Missing</a>')
    with pytest.raises(ValueError, match="Link interno"):
        build.build()
    assert homepage.read_bytes() == original
    (tmp_path / "index.html").write_bytes(original)
    (output / "obsolete.html").touch()
    build.build()
    assert not (output / "obsolete.html").exists()
    assert homepage.read_bytes() == original
