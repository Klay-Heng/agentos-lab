"""Metadata capture stays GET-only and never overwrites an existing snapshot."""

from agentos.models import ResearchSourceSnapshot
from agentos.research.capture import main


def test_capture_saves_a_typed_snapshot_without_any_model_api(tmp_path, monkeypatch):
    observed = []
    body = b"""<feed xmlns="http://www.w3.org/2005/Atom"
      xmlns:s="http://a9.com/-/spec/opensearch/1.1/">
      <s:totalResults>1</s:totalResults><entry>
      <id>http://arxiv.org/abs/2612.00001v1</id><title>Test paper</title>
      <summary>Test security abstract.</summary>
      <author><name>Test author</name></author>
      <category term="cs.CR"/><published>2026-12-01T00:00:00Z</published>
      <updated>2026-12-01T00:00:00Z</updated></entry></feed>"""

    def transport(method, url, **kwargs):
        observed.append((method, url, kwargs))
        return body

    monkeypatch.setattr("agentos.research.capture.request_bytes", transport)
    output = tmp_path / "snapshot.json"
    assert main(["--output", str(output)]) == 0
    snapshot = ResearchSourceSnapshot.model_validate_json(
        output.read_text(encoding="utf-8")
    )
    assert len(snapshot.papers) == 1 and snapshot.query == "cat:cs.CR"
    assert observed[0][0] == "GET" and len(observed) == 1
    assert "Authorization" not in observed[0][2]["headers"]


def test_existing_capture_is_not_overwritten_or_requested_again(tmp_path, monkeypatch):
    output = tmp_path / "snapshot.json"
    output.write_text("retained data", encoding="utf-8")

    def forbidden(*args, **kwargs):
        raise AssertionError("Existing output must reject before network access")

    monkeypatch.setattr("agentos.research.capture.request_bytes", forbidden)
    assert main(["--output", str(output)]) == 2
    assert output.read_text(encoding="utf-8") == "retained data"
