import base64
import logging
import uuid
from functools import wraps

from pydantic_ai import Agent, BinaryContent, ModelMessagesTypeAdapter, ToolFailed
from pydantic_ai.capabilities import Hooks
from pydantic_ai.models.deepseek import DeepSeekChatModel
from pydantic_ai.providers.deepseek import DeepSeekProvider
from pydantic_ai.usage import UsageLimits

from ..config import credential
from ..tools import REGISTRY, current, pop_previews, tool_failure
from ..transcript import active, image_info, recording

LOG = logging.getLogger(__name__)
IMAGE_TOOLS = {"view_image", "video_ingest", "video_digest", "video_frames"}


def visible_parts(message):
    for part in message.parts:
        kind = part.part_kind
        if kind in ("text", "user-prompt", "system-prompt"):
            value = part.content
            if isinstance(value, (list, tuple)):
                value = [
                    image_info(p.media_type, p.data)
                    if isinstance(p, BinaryContent)
                    else p
                    for p in value
                    if isinstance(p, (str, BinaryContent))
                ]
            if kind == "text":
                kind = "assistant"
        elif kind in ("tool-call", "tool-return", "retry-prompt"):
            value = {"name": part.tool_name, "id": part.tool_call_id}
            if kind == "tool-call":
                value["arguments"] = part.args
            else:
                value["result"] = part.content
                if kind == "tool-return":
                    value["status"] = part.outcome
        else:
            continue
        yield {"kind": kind, "value": value}


async def before_request(ctx, request_context):
    trace = active()
    if trace:
        with recording():
            messages = request_context.messages
            if not trace.session:
                trace.session = current.get().state.get("session")
                trace.data["tools"] = [
                    {
                        "name": t.name,
                        "description": t.description,
                        "inputSchema": t.parameters_json_schema,
                    }
                    for t in request_context.model_request_parameters.function_tools
                ]
                for message in messages[:-1]:
                    trace.history.extend(visible_parts(message))
            # The worker already captured each original prompt and JSON correction.
            # Later steps add tool returns, possibly with a separate image prompt.
            if ctx.run_step > 1:
                trace.events.extend(visible_parts(messages[-1]))
            trace.event("request", ctx.run_step)
    return request_context


async def after_request(ctx, *, request_context, response):
    trace = active()
    if trace:
        with recording():
            trace.events.extend(visible_parts(response))
            trace.event(
                "usage",
                {
                    k: getattr(response.usage, k)
                    for k in (
                        "input_tokens",
                        "output_tokens",
                        "cache_read_tokens",
                        "cache_write_tokens",
                    )
                },
            )
            if response.finish_reason:
                trace.event("stop", response.finish_reason)
    return response


def on_tool_error(ctx, *, call, tool_def, args, error):
    raise ToolFailed(tool_failure(call.tool_name, error)) from error


def with_preview(tool):
    @wraps(tool)
    async def call(*args, **kwargs):
        result = await tool(*args, **kwargs)
        images = pop_previews(result)
        if not images:
            return result
        from pydantic_ai import ToolReturn

        return ToolReturn(
            return_value=result,
            content=[
                BinaryContent(
                    data=base64.b64decode(image["data"]), media_type=image["mimeType"]
                )
                for image in images
            ],
        )

    return call


class Backend:
    def __init__(self, app):
        self.app = app
        provider = DeepSeekProvider(api_key=credential("model").read_text().strip())
        self.model = DeepSeekChatModel(app.agent.model, provider=provider)
        settings = {
            "extra_body": {
                "thinking": {"type": "enabled"},
                "reasoning_effort": app.agent.effort,
            }
        }
        self.chat = Agent(
            self.model,
            instructions=app.system,
            capabilities=[
                Hooks(
                    before_model_request=before_request,
                    after_model_request=after_request,
                    tool_execute_error=on_tool_error,
                )
            ],
            tools=[
                with_preview(REGISTRY[k]) if k in IMAGE_TOOLS else REGISTRY[k]
                for k in app.agent.tools
                if k in REGISTRY
            ],
            model_settings=settings,
        )
        self.internal = Agent(
            self.model, instructions=app.system, model_settings=settings
        )
        self.app.state.db.execute(
            "CREATE TABLE IF NOT EXISTS deepseek_history(sid TEXT PRIMARY KEY,messages BLOB)"
        )

    async def start(self):
        pass

    async def close(self):
        pass

    def history(self, sid):
        row = self.app.state.db.execute(
            "SELECT messages FROM deepseek_history WHERE sid=?", (sid,)
        ).fetchone()
        return ModelMessagesTypeAdapter.validate_json(row[0]) if row else []

    def save(self, sid, messages):
        with self.app.state.db:
            self.app.state.db.execute(
                "INSERT OR REPLACE INTO deepseek_history VALUES(?,?)",
                (sid, ModelMessagesTypeAdapter.dump_json(messages)),
            )

    async def ask(self, text, images=(), *, maintenance=False):
        state = self.app.state
        sid = state.get("session")
        if not sid:
            sid = uuid.uuid4().hex
            state.put("session", sid)
        if not maintenance and state.get("tokens", 0) >= self.app.agent.compact_tokens:
            await self.compact()
        prompt = [
            text,
            *[
                BinaryContent(
                    data=base64.b64decode(p["data"]), media_type=p["mimeType"]
                )
                for p in images
            ],
        ]
        result = await (self.internal if maintenance else self.chat).run(
            prompt,
            message_history=self.history(sid),
            usage_limits=UsageLimits(request_limit=20),
        )
        usage = result.usage
        LOG.info(
            "usage agent=%s input=%s cached=%s",
            self.app.agent.code,
            usage.input_tokens,
            usage.cache_read_tokens,
        )
        if not maintenance:
            self.save(sid, result.all_messages())
            state.put("tokens", result.all_messages()[-1].usage.input_tokens)
        return result.output

    async def compact(self):
        sid = self.app.state.get("session")
        if not sid or not self.history(sid):
            return False
        summary = await self.ask(
            "压缩当前聊天上下文。只保留事实、归属和未完成事项。", maintenance=True
        )
        from pydantic_ai.messages import ModelRequest, UserPromptPart

        self.save(
            sid,
            [
                ModelRequest(
                    parts=[UserPromptPart(content="此前上下文摘要：" + summary)]
                )
            ],
        )
        self.app.state.put("tokens", 0)
        self.app.state.invalidate()
        return True
