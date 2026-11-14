from whichllm.models import hf


def test_token_sent_to_hugging_face(monkeypatch):
    monkeypatch.setenv("HF_TOKEN", "hf_test")
    monkeypatch.delenv("HF_ENDPOINT", raising=False)
    assert hf._hf_headers()["Authorization"] == "Bearer hf_test"


def test_no_token_no_header(monkeypatch):
    monkeypatch.delenv("HF_TOKEN", raising=False)
    assert "Authorization" not in hf._hf_headers()


def test_token_not_sent_to_plain_http_mirror(monkeypatch):
    monkeypatch.setenv("HF_TOKEN", "hf_test")
    monkeypatch.setenv("HF_ENDPOINT", "http://mirror.example")
    assert "Authorization" not in hf._hf_headers()
