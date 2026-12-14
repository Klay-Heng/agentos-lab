"""Official DeepSeek wire contract plus source/transport failures, without fees."""

import json
import threading
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from time import monotonic

import pytest

from agentos.core.config import Settings
from agentos.models import PaperResearchInput
from agentos.research.analyzers import ChatCompletionsAnalyzer, FakePaperAnalyzer
from agentos.research.contracts import ResearchFailure
from agentos.research.http import TransportFailure, request_bytes
from agentos.research.sources import ArxivPaperSource, FakePaperSource, build_query


@pytest.fixture
def sample():
    request = PaperResearchInput(
        subscription_id="demo",
        recipient="owner@example.org",
        keywords=["security"],
        categories=["cs.CR"],
    )
    start, end = datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 1, 2, tzinfo=UTC)
    _, papers, _ = FakePaperSource().search(
        request, start, end, deadline=monotonic() + 60
    )
    paper = papers[0]
    draft, _, _ = FakePaperAnalyzer().analyze(
        paper, paper.abstract, request.keywords, deadline=monotonic() + 60
    )
    return request, start, end, paper, draft


def completion(draft, **changes):
    return json.dumps(
        {
            "model": "reported-test-model",
            "choices": [
                {
                    "finish_reason": "stop",
                    "message": {"content": draft.model_dump_json()},
                }
            ],
            "usage": {"prompt_tokens": 200, "completion_tokens": 100},
            **changes,
        }
    ).encode()


@pytest.mark.parametrize(
    "provider,base",
    [
        ("deepseek", "https://api.deepseek.com"),
        ("openai_compatible", "https://models.example.org/v1"),
    ],
)
def test_chat_wire_is_configurable_and_deepseek_is_explicitly_supported(
    sample, provider, base
):
    request, _, _, paper, draft = sample
    observed = []

    def transport(method, url, **kwargs):
        observed.append((method, url, kwargs))
        return completion(draft)

    analyzer = ChatCompletionsAnalyzer(
        Settings(
            _env_file=None,
            model_provider=provider,
            model_base_url=base,
            model_name="configured-model",
            model_api_key="test-key",
        ),
        transport=transport,
    )
    result, usage, reported = analyzer.analyze(
        paper, paper.abstract, request.keywords, deadline=monotonic() + 60
    )
    assert (
        result == draft
        and usage.input_tokens == 200
        and reported == "reported-test-model"
    )
    assert len(observed) == 1
    method, url, kwargs = observed[0]
    assert method == "POST" and url == base + "/chat/completions"
    assert kwargs["headers"]["Authorization"] == "Bearer test-key"
    body = json.loads(kwargs["body"])
    assert body["model"] == "configured-model"
    assert body["response_format"] == {"type": "json_object"}
    assert body["stream"] is False and body["max_tokens"] == 1200
    assert "tools" not in body
    assert ("thinking" in body) == (provider == "deepseek")
    assert json.loads(body["messages"][1]["content"])["abstract"] == paper.abstract


@pytest.mark.parametrize(
    "message,finish,code",
    [
        ({"content": " "}, "stop", "MODEL_INVALID"),
        ({"content": "{}"}, "length", "MODEL_INCOMPLETE"),
        ({"content": "{}", "refusal": "test refusal"}, "stop", "MODEL_REFUSED"),
        ({"content": "not json"}, "stop", "MODEL_INVALID"),
        ({"content": '{"x":1,"x":2}'}, "stop", "MODEL_INVALID"),
        (
            {"content": "{}", "tool_calls": [{"type": "function"}]},
            "stop",
            "MODEL_INVALID",
        ),
    ],
)
def test_provider_invalid_outputs_do_not_trigger_retries(sample, message, finish, code):
    request, _, _, paper, draft = sample
    observed = []

    def transport(*args, **kwargs):
        observed.append(1)
        return completion(
            draft, choices=[{"finish_reason": finish, "message": message}]
        )

    analyzer = ChatCompletionsAnalyzer(
        Settings(_env_file=None, model_api_key="test-key"), transport=transport
    )
    with pytest.raises(ResearchFailure, match=code) as error:
        analyzer.analyze(
            paper, paper.abstract, request.keywords, deadline=monotonic() + 60
        )
    assert error.value.usage.input_tokens == 200
    assert error.value.usage.output_tokens == 100
    assert observed == [1]


@pytest.mark.parametrize(
    "failure,code",
    [
        (TransportFailure("TIMEOUT"), "OUTCOME_UNKNOWN"),
        (TransportFailure("CONNECTION_ERROR"), "OUTCOME_UNKNOWN"),
        (TransportFailure("HTTP_ERROR", status=429), "MODEL_UNAVAILABLE"),
        (TransportFailure("HTTP_ERROR", status=503), "MODEL_UNAVAILABLE"),
    ],
)
def test_model_transport_failure_is_safe_and_never_retried(sample, failure, code):
    request, _, _, paper, _ = sample
    observed = []

    def transport(*args, **kwargs):
        observed.append(1)
        raise failure

    analyzer = ChatCompletionsAnalyzer(
        Settings(_env_file=None, model_api_key="test-key"), transport=transport
    )
    with pytest.raises(ResearchFailure, match=code) as error:
        analyzer.analyze(
            paper, paper.abstract, request.keywords, deadline=monotonic() + 60
        )
    assert "test-key" not in str(error.value)
    assert observed == [1]


def atom_feed(*, total=1, identifier="http://arxiv.org/abs/2601.00001v2"):
    return f"""<feed xmlns="http://www.w3.org/2005/Atom"
      xmlns:opensearch="http://a9.com/-/spec/opensearch/1.1/">
      <opensearch:totalResults>{total}</opensearch:totalResults>
      <entry><id>{identifier}</id><title> Security research </title>
      <summary>Author abstract about security.</summary>
      <author><name>A Researcher</name></author><category term="cs.CR"/>
      <published>2026-01-01T01:00:00Z</published>
      <updated>2026-01-02T01:00:00Z</updated></entry></feed>""".encode()


def test_arxiv_parser_uses_source_identity_and_preserves_metadata():
    papers, total = ArxivPaperSource.parse(atom_feed())
    paper = papers[0]
    assert total == 1 and paper.paper_key == "arxiv:2601.00001"
    assert paper.arxiv_id.endswith("v2") and paper.authors == ("A Researcher",)
    assert paper.abstract == "Author abstract about security."
    assert paper.source == "arxiv"
    assert paper.url == "https://arxiv.org/abs/2601.00001v2"


@pytest.mark.parametrize(
    "body",
    [
        b"not XML",
        b"<!DOCTYPE feed><feed/>",
        b"<feed/>",
        atom_feed(total=2),
        atom_feed(identifier="https://evil.example/abs/2601.00001v1"),
        atom_feed(identifier="http://arxiv.org/api/errors#incorrect_id_format"),
    ],
)
def test_bad_source_response_is_not_an_empty_success(body):
    with pytest.raises(ResearchFailure, match="SOURCE_INVALID"):
        ArxivPaperSource.parse(body)


def test_source_query_has_fixed_dates_categories_and_quoted_literals(sample):
    request, start, end, _, _ = sample
    query = build_query(request, start, end)
    assert query == (
        '(all:"security") AND (cat:cs.CR) '
        "AND submittedDate:[202601010000 TO 202601020000]"
    )


def test_real_http_post_and_no_redirect_leaks(sample):
    request, _, _, paper, draft = sample
    received = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            received.append(
                (
                    self.path,
                    self.headers.get("Authorization"),
                    self.rfile.read(int(self.headers["Content-Length"])),
                )
            )
            if self.path.startswith("/redirect"):
                self.send_response(307)
                self.send_header("Location", "/should-not-be-called")
                self.end_headers()
                return
            data = completion(draft)
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_port}"
        analyzer = ChatCompletionsAnalyzer(
            Settings(
                _env_file=None,
                model_provider="openai_compatible",
                model_base_url=base + "/v1",
                model_name="test-model",
                model_api_key="test-key",
            )
        )
        result, usage, _ = analyzer.analyze(
            paper, paper.abstract, request.keywords, deadline=monotonic() + 10
        )
        assert result == draft and usage.output_tokens == 100
        assert received[0][0] == "/v1/chat/completions"
        assert received[0][1] == "Bearer test-key"
        with pytest.raises(TransportFailure) as error:
            request_bytes(
                "POST",
                base + "/redirect",
                deadline=monotonic() + 10,
                body=b"{}",
                headers={"Authorization": "Bearer test-key"},
            )
        assert error.value.status == 307
        assert len(received) == 2
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
