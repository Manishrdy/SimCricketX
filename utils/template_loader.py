"""
Keep templates in step with the Python code this process is running.

Python modules are read once, at import. Jinja templates are read when they
are first rendered, and in debug mode again whenever the file changes. So a
server that outlives a code change renders NEW templates with OLD routes.
GitHub #224 was exactly that: the stadium catalogue's route and template were
changed together, the running dev server (debug on, reloader off) picked up
only the template, and /stadiums failed with "'filters' is undefined".
Production has the same window between `git pull` and the restart.

The dev reloader is not the answer: matches in progress live in memory, so a
restart on every saved .py file would drop them.

Instead the loader remembers every template source. While the loaded modules
still match the disk, templates load and hot-reload normally. Once one has
changed, the remembered sources are served until the process restarts.
"""

from __future__ import annotations

import logging
import os
import sys

from jinja2 import FileSystemLoader, TemplateNotFound

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), os.pardir))
_THIRD_PARTY = {"venv", ".venv", "site-packages"}

logger = logging.getLogger(__name__)


def _project_modules(root: str) -> list[str]:
    """Source files of the project modules this process has imported."""
    paths = []
    for module in list(sys.modules.values()):
        path = getattr(module, "__file__", None)
        if not isinstance(path, str) or not path.endswith(".py"):
            continue
        path = os.path.abspath(path)
        if path.startswith(root + os.sep) and not _THIRD_PARTY & set(path[len(root):].split(os.sep)):
            paths.append(path)
    return paths


class CodeSyncedLoader(FileSystemLoader):
    def __init__(self, searchpath, root: str = PROJECT_ROOT):
        super().__init__(searchpath)
        self._root = root
        self._mtimes: dict[str, int] = {}
        self._stale = False
        self._sources = {}
        self.code_is_stale()  # record the modules imported so far
        for name in self.list_templates():
            try:
                self._sources[name] = super().get_source(None, name)[:2]
            except (OSError, UnicodeDecodeError, TemplateNotFound):
                continue  # e.g. .DS_Store; a real template still loads live

    def code_is_stale(self) -> bool:
        """True once a loaded module's file differs from when it was first seen."""
        if self._stale:
            return True
        for path in _project_modules(self._root):
            try:
                mtime = os.stat(path).st_mtime_ns
            except OSError:
                mtime = -1  # deleted or renamed
            if self._mtimes.setdefault(path, mtime) != mtime:
                self._stale = True
                logger.warning(
                    "%s changed after this server started. Templates are frozen "
                    "at their last matching version; restart to load the new code.",
                    os.path.relpath(path, self._root))
                return True
        return False

    def get_source(self, environment, template):
        if self.code_is_stale() and template in self._sources:
            source, filename = self._sources[template]
            return source, filename, lambda: True
        source, filename, unchanged = super().get_source(environment, template)
        self._sources[template] = source, filename
        return source, filename, lambda: self.code_is_stale() or unchanged()
