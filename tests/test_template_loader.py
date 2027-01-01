"""A running server must not render newer templates with older routes
(GitHub #224: /stadiums failed with "'filters' is undefined")."""

import os
import sys
import time
import types

import pytest
from jinja2 import Environment, StrictUndefined

from utils.template_loader import CodeSyncedLoader


def write(path, text, mtime):
    path.write_text(text)
    os.utime(path, (mtime, mtime))


@pytest.fixture
def project(tmp_path, monkeypatch):
    (tmp_path / "templates").mkdir()
    write(tmp_path / "routes_demo.py", "", 1000)
    write(tmp_path / "templates" / "page.html", "old {{ kind }}", 1000)
    module = types.ModuleType("routes_demo")
    module.__file__ = str(tmp_path / "routes_demo.py")
    monkeypatch.setitem(sys.modules, "routes_demo", module)
    return tmp_path


def make_env(project):
    loader = CodeSyncedLoader(str(project / "templates"), root=str(project))
    return Environment(loader=loader, auto_reload=True, undefined=StrictUndefined)


def render(env, name="page.html"):
    return env.get_template(name).render(kind="official")


def change_route_and_template(project):
    write(project / "routes_demo.py", "filters = {}", 2000)
    write(project / "templates" / "page.html", "new {{ filters.q }}", 2000)


@pytest.mark.parametrize("rendered_before", [True, False])
def test_old_code_keeps_its_templates(project, rendered_before, caplog):
    env = make_env(project)
    if rendered_before:
        assert render(env) == "old official"
    change_route_and_template(project)
    assert render(env) == "old official"
    assert render(env) == "old official"
    assert caplog.text.count("restart to load the new code") == 1


def test_restart_picks_up_the_new_template(project):
    change_route_and_template(project)
    assert make_env(project).get_template("page.html").render(filters={"q": "x"}) == "new x"


def test_template_only_edits_still_hot_reload_and_are_kept(project):
    env = make_env(project)
    assert render(env) == "old official"
    write(project / "templates" / "page.html", "edited {{ kind }}", 1500)
    assert render(env) == "edited official"
    change_route_and_template(project)
    assert render(env) == "edited official"


def test_deleted_module_counts_as_changed(project):
    env = make_env(project)
    (project / "routes_demo.py").unlink()
    write(project / "templates" / "page.html", "new {{ filters.q }}", 2000)
    assert render(env) == "old official"


def test_module_imported_and_changed_after_boot_counts_as_changed(project, monkeypatch):
    env = make_env(project)
    late = types.ModuleType("late_demo")
    late.__file__ = str(project / "late_demo.py")
    # Explicitly after boot: Linux file times can lag the clock by a few ms.
    write(project / "late_demo.py", "", time.time() + 1)
    monkeypatch.setitem(sys.modules, "late_demo", late)
    write(project / "templates" / "page.html", "new {{ filters.q }}", 2000)
    assert render(env) == "old official"


def test_template_removed_with_its_route_still_renders(project):
    env = make_env(project)
    write(project / "routes_demo.py", "changed", 2000)
    (project / "templates" / "page.html").unlink()
    assert render(env) == "old official"


def test_unchanged_templates_never_scan_the_modules(project, monkeypatch):
    env = make_env(project)
    monkeypatch.setattr(env.loader, "code_is_stale", lambda: pytest.fail("scanned"))
    assert render(env) == render(env) == "old official"


def test_app_uses_the_loader(app):
    assert isinstance(app.jinja_loader, CodeSyncedLoader)
    assert "stadiums.html" in app.jinja_loader._sources
