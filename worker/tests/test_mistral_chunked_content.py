"""
test_mistral_chunked_content.py: a chunked `content` (thinking + text, as
mistral-large-latest answers since December 2026) is read as its text chunk.

Run with:
    cd /Users/cyrilleger/CARBON-WORLD
    source venv/bin/activate
    python -m pytest worker/tests/test_mistral_chunked_content.py -v -p no:anchorpy
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import ollama_client  # noqa: E402

# Shape observed live on the VPS on 2026-12-05 (mistral-large-latest).
CHUNKED = {
    "choices": [{"message": {"content": [
        {"type": "thinking", "thinking": [{"type": "text", "text": "The user wants {\"ok\": false}?"}], "closed": True},
        {"type": "text", "text": "{\"ok\": true}"},
    ]}}]
}


def test_chunked_content_keeps_the_text_chunk_only():
    raw = ollama_client._extract_content(CHUNKED, "Mistral", "t")
    assert raw == "{\"ok\": true}"
    assert ollama_client._parse_json_response(raw, "t") == {"ok": True}


def test_thinking_only_falls_back_to_thinking_text():
    data = {"choices": [{"message": {"content": [
        {"type": "thinking", "thinking": [{"type": "text", "text": "answer {\"ok\": true}"}]},
    ]}}]}
    raw = ollama_client._extract_content(data, "Mistral", "t")
    assert ollama_client._parse_json_response(raw, "t") == {"ok": True}


def test_plain_string_content_is_unchanged():
    data = {"choices": [{"message": {"content": "{\"a\": 1}"}}]}
    assert ollama_client._extract_content(data, "Mistral", "t") == "{\"a\": 1}"
