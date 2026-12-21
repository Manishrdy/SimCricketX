"""Public URLs must remain stable when repository files move."""

from pathlib import Path

import pytest


@pytest.mark.parametrize("url,filename", [
    ("/robots.txt", "robots.txt"),
    ("/llm.txt", "llm.txt"),
    ("/llms.txt", "llm.txt"),
    ("/security.txt", "security.txt"),
    ("/.well-known/security.txt", "security.txt"),
])
def test_public_text_file(client, url, filename):
    response = client.get(url)
    assert response.status_code == 200
    assert response.mimetype == "text/plain"
    assert response.data == (Path(client.application.root_path) / "public" / filename).read_bytes()
