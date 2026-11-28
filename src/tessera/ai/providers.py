"""The three protocols an assistant can speak, over plain HTTP (ADR-0010).

* ``openai``: any endpoint that speaks the Chat Completions API (the official service, gateways,
  and local servers such as Ollama or vLLM). ``base_url`` is the API root, such as
  ``https://api.openai.com/v1`` or ``http://127.0.0.1:11434/v1``.
* ``anthropic``: any endpoint that speaks the Messages API (the official service, gateways, and
  local servers such as Ollama). ``base_url`` is the root, such as ``https://api.anthropic.com``.
* ``bedrock``: Amazon Bedrock's Converse API, with an Amazon Bedrock API key
  (AWS_BEARER_TOKEN_BEDROCK) or access keys from the environment (signed with SigV4).

Every provider takes the same conversation and tools and answers with the same events, so the
rest of Tessera never knows which one is in use. Messages in that common shape are
``{"role": "user", "text"}``, ``{"role": "assistant", "text", "tool_calls", "native"}``, and
``{"role": "tool", "id", "name", "content"}``; tools are ``{"name", "description",
"parameters"}`` (a JSON schema). Events are ``{"type": "text", "text"}``, ``{"type":
"tool_call", "id", "name", "arguments"}``, ``{"type": "turn", "provider", "content"}``, and
finally ``{"type": "done", "stop", "usage"}``.

A ``turn`` event carries the reply in the provider's own shape, thinking included, for the
assistant message that follows it in a tool loop (as ``native``): current Claude models think
before they answer and must be given their thinking back, unchanged, with the tool results.

Only what the configuration sets is sent: no ``temperature`` unless one is given, since current
Claude models refuse any. A reply that ends short of an answer raises: :class:`CutOff` when it
reached ``max_tokens`` (or the model's context window), :class:`Declined` when the model, or a
filter in front of it, declined.
"""

from __future__ import annotations

import base64
import json
import os
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote

import httpx

from tessera.ai.eventstream import frames
from tessera.ai.sigv4 import sign
from tessera.config import AIConfig
from tessera.core.errors import TesseraError

Event = dict[str, Any]


class ProviderError(TesseraError):
    """The provider could not be reached, refused, or answered something unreadable."""


class CutOff(ProviderError):
    """The reply reached its token limit, or the model's context window, before it finished."""


class Declined(ProviderError):
    """The model, or a filter in front of it, declined to answer."""


# Stop reasons, in each protocol's words, that mean the reply is not a whole answer.
CUT_OFF = ("max_tokens", "length")
DECLINED = ("refusal", "content_filter", "content_filtered", "guardrail_intervened")
UNREADABLE = ("malformed_model_output", "malformed_tool_use")


def finished(name: str, config: AIConfig, stop: str | None, detail: str = "") -> None:
    """Raise when a reply ended short of an answer; return when it ended as it should."""
    if stop in CUT_OFF:
        limit = f"{config.output_tokens:,}"
        raise CutOff(f"{name}: the reply was cut off at {limit} tokens before it finished "
                     "(thinking counts toward the limit); raise [ai] max_tokens")  # fmt: skip
    if stop == "model_context_window_exceeded":
        raise CutOff(f"{name}: the conversation no longer fits in the model's context window")
    if stop in DECLINED:
        raise Declined(f"{name}: the model declined to answer (stop reason {stop}{detail})")
    if stop in UNREADABLE:
        raise ProviderError(f"{name}: the model's reply could not be read (stop reason {stop})")


@dataclass
class Reply:
    """A whole answer, collected from the events."""

    text: str = ""
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    stop: str | None = None
    usage: dict[str, int] = field(default_factory=dict)
    turn: list[dict[str, Any]] = field(default_factory=list)  # the reply in the provider's shape


def collect(events: Iterator[Event]) -> Reply:
    reply = Reply()
    for event in events:
        if event["type"] == "text":
            reply.text += event["text"]
        elif event["type"] == "tool_call":
            reply.tool_calls.append({k: event[k] for k in ("id", "name", "arguments")})
        elif event["type"] == "turn":
            reply.turn = event["content"]
        elif event["type"] == "done":
            reply.stop, reply.usage = event.get("stop"), event.get("usage") or {}
    return reply


def _arguments(text: str) -> dict[str, Any]:
    try:
        value = json.loads(text or "{}")
    except json.JSONDecodeError as exc:
        message = f"The model sent tool arguments that are not JSON: {text[:200]}"
        raise ProviderError(message) from exc
    return value if isinstance(value, dict) else {}


class Provider:
    name = ""

    def __init__(self, config: AIConfig, env: Mapping[str, str] | None = None,
                 transport: httpx.BaseTransport | None = None) -> None:  # fmt: skip
        self.config = config
        self.env = os.environ if env is None else env
        extra = {}
        for header in config.headers:
            name, _, value = header.partition(":")
            extra[name.strip()] = value.strip()
        self.client = httpx.Client(timeout=config.timeout_seconds, transport=transport,
                                   headers=extra)  # fmt: skip

    def close(self) -> None:
        self.client.close()

    def stream(self, system: str, messages: list[dict[str, Any]],
               tools: list[dict[str, Any]] | None = None, *,
               use_tools: bool = True) -> Iterator[Event]:  # fmt: skip
        """Stream a reply. ``tools`` are the tools of the whole conversation; ``use_tools=False``
        asks for an answer without calling them, while keeping them defined (a conversation's
        tools stay the same from its first request to its last)."""
        raise NotImplementedError

    def complete(self, system: str, messages: list[dict[str, Any]],
                 tools: list[dict[str, Any]] | None = None, *,
                 use_tools: bool = True) -> Reply:  # fmt: skip
        return collect(self.stream(system, messages, tools, use_tools=use_tools))

    def _native(self, message: dict[str, Any]) -> list[dict[str, Any]] | None:
        """An assistant message's reply in this provider's own shape, if it has one."""
        native = message.get("native") or {}
        return native.get("content") if native.get("provider") == self.name else None

    def _post(self, url: str, body: dict[str, Any], headers: dict[str, str]) -> httpx.Response:
        try:
            request = self.client.build_request("POST", url, json=body, headers=headers)
            response = self.client.send(self._sign(request), stream=True)
        except httpx.HTTPError as exc:
            raise ProviderError(f"{self.name}: could not reach {url}: {exc}") from exc
        if response.status_code >= 400:
            detail = response.read().decode("utf-8", "replace")[:500]
            response.close()
            raise ProviderError(f"{self.name}: {response.status_code} from {url}: {detail}")
        return response

    def _sign(self, request: httpx.Request) -> httpx.Request:
        return request


class OpenAIProvider(Provider):
    """The Chat Completions API, streamed as server-sent events."""

    name = "openai"

    def _messages(self, system: str, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = [{"role": "system", "content": system}] if system else []
        for m in messages:
            if m["role"] == "tool":
                out.append({"role": "tool", "tool_call_id": m["id"], "content": m["content"]})
            elif m["role"] == "assistant" and m.get("tool_calls"):
                out.append({"role": "assistant", "content": m.get("text") or None,
                            "tool_calls": [{"id": c["id"], "type": "function",
                                            "function": {"name": c["name"],
                                                         "arguments": json.dumps(c["arguments"])}}
                                           for c in m["tool_calls"]]})  # fmt: skip
            else:
                out.append({"role": m["role"], "content": m.get("text") or ""})
        return out

    def stream(self, system: str, messages: list[dict[str, Any]],
               tools: list[dict[str, Any]] | None = None, *,
               use_tools: bool = True) -> Iterator[Event]:  # fmt: skip
        body: dict[str, Any] = {
            "model": self.config.model, "messages": self._messages(system, messages),
            "max_tokens": self.config.output_tokens,
            "stream": True, "stream_options": {"include_usage": True},
        }  # fmt: skip
        if self.config.temperature is not None:
            body["temperature"] = self.config.temperature
        if tools:
            body["tools"] = [{"type": "function", "function": t} for t in tools]
            if not use_tools:
                body["tool_choice"] = "none"
        headers = {"Accept": "text/event-stream"}
        key = self.env.get(self.config.key_env) if self.config.key_env else None
        if key:
            headers["Authorization"] = f"Bearer {key}"
        response = self._post(f"{self.config.url}/chat/completions", body, headers)
        calls: dict[int, dict[str, Any]] = {}
        stop, usage, refusal = None, {}, ""
        try:
            for line in response.iter_lines():
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    break
                chunk = json.loads(data)
                if chunk.get("usage"):
                    u = chunk["usage"]
                    usage = {"input": u.get("prompt_tokens", 0),
                             "output": u.get("completion_tokens", 0)}  # fmt: skip
                for choice in chunk.get("choices") or []:
                    delta = choice.get("delta") or {}
                    if delta.get("content"):
                        yield {"type": "text", "text": delta["content"]}
                    refusal += delta.get("refusal") or ""
                    for call in delta.get("tool_calls") or []:
                        empty = {"id": "", "name": "", "arguments": ""}
                        slot = calls.setdefault(call.get("index", len(calls)), empty)
                        fn = call.get("function") or {}
                        slot["id"] = call.get("id") or slot["id"]
                        slot["name"] = fn.get("name") or slot["name"]
                        slot["arguments"] += fn.get("arguments") or ""
                    stop = choice.get("finish_reason") or stop
        except json.JSONDecodeError as exc:
            raise ProviderError(f"openai: an unreadable event: {exc}") from exc
        finally:
            response.close()
        if refusal:
            raise Declined(f"openai: the model declined to answer: {refusal[:200]}")
        finished(self.name, self.config, stop)
        for i in sorted(calls):
            c = calls[i]
            yield {"type": "tool_call", "id": c["id"] or f"call_{i}", "name": c["name"],
                   "arguments": _arguments(c["arguments"])}  # fmt: skip
        yield {"type": "done", "stop": stop, "usage": usage}


class AnthropicProvider(Provider):
    """The Messages API, streamed as server-sent events."""

    name = "anthropic"

    def _messages(self, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for m in messages:
            if m["role"] == "tool":
                block = {"type": "tool_result", "tool_use_id": m["id"], "content": m["content"]}
                if out and out[-1]["role"] == "user" and isinstance(out[-1]["content"], list):
                    out[-1]["content"].append(block)  # results of one turn go together
                else:
                    out.append({"role": "user", "content": [block]})
            elif m["role"] == "assistant":
                native = self._native(m)
                if native:  # the reply as it came, thinking and all, as the API requires
                    out.append({"role": "assistant", "content": native})
                    continue
                content: list[dict[str, Any]] = []
                if m.get("text"):
                    content.append({"type": "text", "text": m["text"]})
                for c in m.get("tool_calls") or []:
                    content.append({"type": "tool_use", "id": c["id"], "name": c["name"],
                                    "input": c["arguments"]})  # fmt: skip
                out.append({"role": "assistant", "content": content or ""})
            else:
                out.append({"role": "user", "content": m.get("text") or ""})
        return out

    def stream(self, system: str, messages: list[dict[str, Any]],
               tools: list[dict[str, Any]] | None = None, *,
               use_tools: bool = True) -> Iterator[Event]:  # fmt: skip
        body: dict[str, Any] = {
            "model": self.config.model, "messages": self._messages(messages),
            "max_tokens": self.config.output_tokens, "stream": True,
        }  # fmt: skip
        if self.config.temperature is not None:
            body["temperature"] = self.config.temperature
        if system:
            body["system"] = system
        if tools:
            body["tools"] = [{"name": t["name"], "description": t["description"],
                              "input_schema": t["parameters"]} for t in tools]  # fmt: skip
            if not use_tools:
                body["tool_choice"] = {"type": "none"}
        headers = {"anthropic-version": "2023-06-01", "Accept": "text/event-stream"}
        key = self.env.get(self.config.key_env) if self.config.key_env else None
        if key:
            headers["x-api-key"] = key
        response = self._post(f"{self.config.url}/v1/messages", body, headers)
        blocks: dict[int, dict[str, Any]] = {}  # the reply's content blocks, as they arrive
        stop, detail, usage = None, "", {"input": 0, "output": 0}
        try:
            for line in response.iter_lines():
                if not line.startswith("data:"):
                    continue
                event = json.loads(line[5:].strip() or "{}")
                kind = event.get("type")
                if kind == "message_start":
                    u = (event.get("message") or {}).get("usage") or {}
                    usage["input"] = u.get("input_tokens", 0)
                elif kind == "content_block_start":
                    block = dict(event.get("content_block") or {})
                    blocks[event.get("index", 0)] = block
                    if block.get("type") == "text" and block.get("text"):
                        yield {"type": "text", "text": block["text"]}
                elif kind == "content_block_delta":
                    block = blocks.setdefault(event.get("index", 0), {})
                    delta = event.get("delta") or {}
                    if delta.get("type") == "text_delta":
                        block["text"] = block.get("text", "") + delta.get("text", "")
                        yield {"type": "text", "text": delta.get("text", "")}
                    elif delta.get("type") == "input_json_delta":
                        block["json"] = block.get("json", "") + delta.get("partial_json", "")
                    elif delta.get("type") == "thinking_delta":
                        block["thinking"] = block.get("thinking", "") + delta.get("thinking", "")
                    elif delta.get("type") == "signature_delta":
                        block["signature"] = block.get("signature", "") + delta.get("signature", "")
                elif kind == "message_delta":
                    said = event.get("delta") or {}
                    stop = said.get("stop_reason") or stop
                    category = (said.get("stop_details") or {}).get("category")
                    detail = f", {category}" if category else detail
                    out = (event.get("usage") or {}).get("output_tokens")
                    usage["output"] = out if out is not None else usage["output"]
                elif kind == "error":
                    raise ProviderError(f"anthropic: {event.get('error')}")
        except json.JSONDecodeError as exc:
            raise ProviderError(f"anthropic: an unreadable event: {exc}") from exc
        finally:
            response.close()
        finished(self.name, self.config, stop, detail)
        content: list[dict[str, Any]] = []
        calls: list[Event] = []
        for i in sorted(blocks):
            block = {k: v for k, v in blocks[i].items() if v is not None}
            if block.get("type") == "tool_use":
                given = block.pop("json", "")
                block["input"] = _arguments(given) if given else block.get("input") or {}
                calls.append({"type": "tool_call", "id": block.get("id"),
                              "name": block.get("name"), "arguments": block["input"]})  # fmt: skip
            elif block.get("type") == "text" and not block.get("text"):
                continue  # an empty text block cannot be sent back
            content.append(block)
        yield {"type": "turn", "provider": self.name, "content": content}
        yield from calls
        yield {"type": "done", "stop": stop, "usage": usage}


class BedrockProvider(Provider):
    """Amazon Bedrock's Converse API, streamed as an AWS event stream (ConverseStream)."""

    name = "bedrock"

    def _messages(self, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for m in messages:
            if m["role"] == "tool":
                block = {"toolResult": {"toolUseId": m["id"], "content": [{"text": m["content"]}]}}
                if out and out[-1]["role"] == "user" and "toolResult" in out[-1]["content"][0]:
                    out[-1]["content"].append(block)
                else:
                    out.append({"role": "user", "content": [block]})
            elif m["role"] == "assistant":
                native = self._native(m)
                if native:  # the reply as it came, reasoning and all, as the model requires
                    out.append({"role": "assistant", "content": native})
                    continue
                content: list[dict[str, Any]] = [{"text": m["text"]}] if m.get("text") else []
                for c in m.get("tool_calls") or []:
                    content.append({"toolUse": {"toolUseId": c["id"], "name": c["name"],
                                                "input": c["arguments"]}})  # fmt: skip
                out.append({"role": "assistant", "content": content or [{"text": ""}]})
            else:
                out.append({"role": "user", "content": [{"text": m.get("text") or ""}]})
        return out

    def _sign(self, request: httpx.Request) -> httpx.Request:
        token = self.env.get(self.config.api_key_env or "AWS_BEARER_TOKEN_BEDROCK")
        if token:
            request.headers["Authorization"] = f"Bearer {token}"
            return request
        access, secret = self.env.get("AWS_ACCESS_KEY_ID"), self.env.get("AWS_SECRET_ACCESS_KEY")
        if not (access and secret):
            raise ProviderError("bedrock: set AWS_BEARER_TOKEN_BEDROCK (an Amazon Bedrock API "
                                "key), or AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY")  # fmt: skip
        body = request.read()
        headers = {"content-type": request.headers.get("content-type", "application/json"),
                   "host": request.url.netloc.decode()}  # fmt: skip
        signed = sign("POST", str(request.url), headers, body, access_key=access, secret_key=secret,
                      session_token=self.env.get("AWS_SESSION_TOKEN"), region=self.config.region,
                      service="bedrock")  # fmt: skip
        for k, v in signed.items():
            request.headers[k] = v
        return request

    def stream(self, system: str, messages: list[dict[str, Any]],
               tools: list[dict[str, Any]] | None = None, *,
               use_tools: bool = True) -> Iterator[Event]:  # fmt: skip
        # Converse has no way to forbid tool calls, so use_tools=False keeps them on offer; the
        # tools must stay defined anyway once the conversation holds tool calls and results.
        inference: dict[str, Any] = {"maxTokens": self.config.output_tokens}
        if self.config.temperature is not None:
            inference["temperature"] = self.config.temperature
        body: dict[str, Any] = {"messages": self._messages(messages), "inferenceConfig": inference}
        if system:
            body["system"] = [{"text": system}]
        if tools:
            body["toolConfig"] = {"tools": [{"toolSpec": {
                "name": t["name"], "description": t["description"],
                "inputSchema": {"json": t["parameters"]}}} for t in tools]}  # fmt: skip
        url = f"{self.config.url}/model/{quote(self.config.model, safe='')}/converse-stream"
        response = self._post(url, body, {"Accept": "application/vnd.amazon.eventstream"})
        blocks: dict[int, dict[str, Any]] = {}  # the reply's content blocks, as they arrive
        stop, usage = None, {}
        try:
            for headers, payload in frames(response.iter_bytes()):
                kind = headers.get(":event-type")
                if headers.get(":message-type") == "exception":
                    said = payload.decode("utf-8", "replace")[:300]
                    raise ProviderError(f"bedrock: {kind}: {said}")
                data = json.loads(payload or b"{}")
                if kind == "contentBlockStart":
                    start = (data.get("start") or {}).get("toolUse")
                    if start:
                        blocks[data.get("contentBlockIndex", 0)] = {"toolUse": {
                            "toolUseId": start.get("toolUseId"), "name": start.get("name")},
                            "json": ""}  # fmt: skip
                elif kind == "contentBlockDelta":
                    block = blocks.setdefault(data.get("contentBlockIndex", 0), {})
                    delta = data.get("delta") or {}
                    if "text" in delta:
                        block["text"] = block.get("text", "") + delta["text"]
                        yield {"type": "text", "text": delta["text"]}
                    elif "toolUse" in delta:
                        block["json"] = block.get("json", "") + (
                            delta["toolUse"].get("input") or ""
                        )
                    elif "reasoningContent" in delta:
                        _reasoning(block, delta["reasoningContent"])
                elif kind == "messageStop":
                    stop = data.get("stopReason")
                elif kind == "metadata":
                    u = data.get("usage") or {}
                    usage = {"input": u.get("inputTokens", 0), "output": u.get("outputTokens", 0)}
        except json.JSONDecodeError as exc:
            raise ProviderError(f"bedrock: an unreadable event: {exc}") from exc
        finally:
            response.close()
        finished(self.name, self.config, stop)
        content: list[dict[str, Any]] = []
        calls: list[Event] = []
        for i in sorted(blocks):
            block = blocks[i]
            if "toolUse" in block:
                use = {**block["toolUse"], "input": _arguments(block.get("json", ""))}
                content.append({"toolUse": use})
                calls.append({"type": "tool_call", "id": use["toolUseId"], "name": use["name"],
                              "arguments": use["input"]})  # fmt: skip
            elif "reasoning" in block:
                content.append({"reasoningContent": _reasoning_block(block["reasoning"])})
            elif block.get("text"):
                content.append({"text": block["text"]})
        yield {"type": "turn", "provider": self.name, "content": content}
        yield from calls
        yield {"type": "done", "stop": stop, "usage": usage}


def _reasoning(block: dict[str, Any], delta: dict[str, Any]) -> None:
    """Add a reasoning delta to its block: text and its signature, or redacted content."""
    reasoning = block.setdefault("reasoning", {"text": "", "signature": "", "redacted": b""})
    reasoning["text"] += delta.get("text") or ""
    reasoning["signature"] += delta.get("signature") or ""
    if delta.get("redactedContent"):
        reasoning["redacted"] += base64.b64decode(delta["redactedContent"])


def _reasoning_block(reasoning: dict[str, Any]) -> dict[str, Any]:
    """A reasoning block as Converse takes it back: unchanged, its signature included."""
    if reasoning["redacted"]:
        return {"redactedContent": base64.b64encode(reasoning["redacted"]).decode()}
    text: dict[str, Any] = {"text": reasoning["text"]}
    if reasoning["signature"]:
        text["signature"] = reasoning["signature"]
    return {"reasoningText": text}


PROVIDERS: dict[str, type[Provider]] = {
    "openai": OpenAIProvider,
    "anthropic": AnthropicProvider,
    "bedrock": BedrockProvider,
}


def make(config: AIConfig, env: Mapping[str, str] | None = None,
         transport: httpx.BaseTransport | None = None) -> Provider:  # fmt: skip
    if not config.enabled:
        raise ProviderError("The assistant is not enabled.")
    kind = PROVIDERS.get(config.provider)
    if kind is None:
        raise ProviderError(f"Unknown provider {config.provider!r}.")
    return kind(config, env, transport)


__all__ = ["PROVIDERS", "CutOff", "Declined", "Provider", "ProviderError", "Reply", "collect",
           "finished", "make"]  # fmt: skip
