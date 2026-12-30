from openai import AsyncOpenAI
from lib.data_loader import Data
from discord import Interaction
import lib.bot_tools as bot_tools
from typing import Optional
import datetime
import base64
import json


def _json_clean(obj):
    if hasattr(obj, "model_dump"):
        obj = obj.model_dump(exclude_none=True)
    if isinstance(obj, dict):
        return {k: _json_clean(v) for k, v in obj.items() if v is not None}
    if isinstance(obj, list):
        return [_json_clean(item) for item in obj]
    if isinstance(obj, bytes):
        return base64.b64encode(obj).decode("utf-8")
    return obj


def serialize_message(message) -> dict:
    if hasattr(message, "model_dump"):
        message = message.model_dump(exclude_none=True)

    if isinstance(message, dict) and "message" in message:
        msg_obj = message["message"]
        if hasattr(msg_obj, "model_dump"):
            message = msg_obj.model_dump(exclude_none=True)
        else:
            message = msg_obj

    if isinstance(message, dict):
        return _json_clean(message)

    return {"role": "assistant", "content": str(message)}


def _encode_image_data_url(image_bytes: bytes) -> str:
    if image_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        mime = "image/png"
    elif image_bytes.startswith((b"\xff\xd8\xff",)):
        mime = "image/jpeg"
    elif image_bytes.startswith((b"GIF87a", b"GIF89a")):
        mime = "image/gif"
    elif image_bytes.startswith((b"RIFF",)) and image_bytes[8:12] == b"WEBP":
        mime = "image/webp"
    else:
        mime = "image/jpeg"
    b64 = base64.b64encode(image_bytes).decode("utf-8")
    return f"data:{mime};base64,{b64}"


def _normalize_history_message(msg: dict) -> dict:
    # convert stored messages (previously ollama-style) to openai format

    msg = dict(msg)
    role = msg.get("role")

    # old ollama tool result format: {"role":"tool","tool_name":...,"content":...}
    if role == "tool":
        out = {
            "role": "tool",
            "content": msg.get("content", ""),
        }
        if msg.get("tool_call_id"):
            out["tool_call_id"] = msg["tool_call_id"]
        if msg.get("name"):
            out["name"] = msg["name"]
        elif msg.get("tool_name"):
            out["name"] = msg["tool_name"]
        # openai requires tool_call_id
        if "tool_call_id" not in out:
            out["tool_call_id"] = msg.get("name") or msg.get("tool_name") or "unknown_tool_call"
        return out

    # assistant tool calls may be stored as ollama message objects
    if role == "assistant" and msg.get("tool_calls"):
        tool_calls = []
        for i, tc in enumerate(msg.get("tool_calls") or []):
            tc = _json_clean(tc)
            func = tc.get("function") or {}
            args = func.get("arguments", "")
            if not isinstance(args, str):
                args = json.dumps(args)
            tool_calls.append(
                {
                    "id": tc.get("id") or f"call_{i}",
                    "type": tc.get("type") or "function",
                    "function": {
                        "name": func.get("name", ""),
                        "arguments": args,
                    },
                }
            )
        out = {"role": "assistant"}
        if msg.get("content"):
            out["content"] = msg["content"]
        if tool_calls:
            out["tool_calls"] = tool_calls
        return out

    # old ollama image format: {"role":"user","content":"...","images":[bytes/base64]}
    if msg.get("images"):
        content = msg.get("content") or ""
        parts = [{"type": "text", "text": content}]
        for img in msg.get("images") or []:
            if isinstance(img, bytes):
                url = _encode_image_data_url(img)
            elif isinstance(img, str):
                # may already be base64 or data url
                if img.startswith("data:"):
                    url = img
                else:
                    try:
                        url = _encode_image_data_url(base64.b64decode(img))
                    except Exception:
                        url = f"data:image/jpeg;base64,{img}"
            else:
                continue
            parts.append({"type": "image_url", "image_url": {"url": url}})
        return {"role": role or "user", "content": parts}

    # pass through normal messages.
    out = {"role": role, "content": msg.get("content", "")}
    if "name" in msg:
        out["name"] = msg["name"]
    if "tool_calls" in msg:
        out["tool_calls"] = msg["tool_calls"]
    if "tool_call_id" in msg:
        out["tool_call_id"] = msg["tool_call_id"]
    return out


class Chatbot:
    def __init__(
        self,
        datapath,
        basemodel,
        instruction,
        keep_media_turns,
        openai_api_key,
        openai_server,
        max_history=-1,
    ):
        self.basemodel = basemodel
        self.instruction = instruction
        self.keep_media_turns = keep_media_turns
        self.max_history = max_history
        self.db = Data(datapath)

        base_url = (openai_server or "").rstrip("/")

        self.client = AsyncOpenAI(
            base_url=base_url,
            api_key=openai_api_key,
        )
        # bot_tools.add_ollama_web_tools(self.client)

    def _history_slide(self, chat_data: list):
        if self.max_history < 0:
            return
        # prune tool messages
        while len(chat_data) > self.max_history:
            removed = chat_data.pop(0)
            if removed.get("tool_calls") or removed.get("role") == "tool":
                while chat_data and chat_data[0].get("role") == "tool":
                    chat_data.pop(0)
                if chat_data and chat_data[0].get("role") == "assistant" and chat_data[0].get("tool_calls"):
                    chat_data.pop(0)
            while chat_data and chat_data[0].get("role") == "tool":
                chat_data.pop(0)

    async def chat(
        self,
        content: str,
        role: str,
        additional_instruction: str,
        think: str,
        no_reply: bool,
        interaction: Interaction,
        images: Optional[list[bytes]] = None,
    ):
        data, _, _ = self.db.get_data(interaction, {"messages": []})
        chat_data = data["messages"]

        instruction = {
            "role": "system",
            "content": self.instruction + "\n" + additional_instruction,
        }
        normalized_history = [_normalize_history_message(m) for m in chat_data]
        new_messages = [instruction] + normalized_history

        if role:
            user_tag = ""
            if role == "user":
                now = datetime.datetime.now()
                ts = now.strftime("%d/%m %H:%M")
                user_tag = f"[{interaction.user.display_name}, at {ts}]: "

            message = {
                "role": role,
                "content": user_tag + content,
            }

            if images:
                # lazy loading because it keeps segfaulting, no idea why
                from lib.image_process import compress_image

                parts = [{"type": "text", "text": user_tag + content}]
                for image in images:
                    compressed = compress_image(image)
                    parts.append(
                        {
                            "type": "image_url",
                            "image_url": {"url": _encode_image_data_url(compressed)},
                        }
                    )
                message["content"] = parts

            new_messages += [message]
            self.add_response(message, interaction)

        if no_reply:
            return

        kwargs = {
            "model": self.basemodel,
            "messages": new_messages,
            "temperature": 0.7,
            "stream": True,
        }

        tools = bot_tools.get_openai_tools()
        if tools:
            kwargs["tools"] = tools

        if think and think != "off":
            kwargs["reasoning_effort"] = think

        return await self.client.chat.completions.create(**kwargs)

    def prune_media(
        self,
        chat_data,
        full_sweep=False,
    ):
        turn_count = 0
        for i in range(1, len(chat_data) + 1):
            if chat_data[-i].get("role") == "assistant":
                turn_count += 1

            if turn_count > 2 * self.keep_media_turns and not full_sweep:
                break

            if turn_count > self.keep_media_turns:
                # old ollama format
                if "images" in chat_data[-i]:
                    chat_data[-i].pop("images")
                if "audio" in chat_data[-i]:
                    chat_data[-i].pop("audio")
                # openai multimodal format
                content = chat_data[-i].get("content")
                if isinstance(content, list):
                    chat_data[-i]["content"] = "".join(
                        part.get("text", "")
                        for part in content
                        if isinstance(part, dict) and part.get("type") == "text"
                    )

    def add_response(self, message, interaction: Interaction):
        data, target_id, target_type = self.db.get_data(
            interaction,
            {"messages": []},
        )
        chat_data = data["messages"]
        chat_data.append(serialize_message(message))
        self._history_slide(chat_data)
        self.prune_media(chat_data)
        self.db.save_data(data, target_id, target_type)

    def add_bot_response(self, content, interaction: Interaction, tool_calls=None):
        message = {"role": "assistant"}
        if content:
            message["content"] = content
        if tool_calls:
            message["tool_calls"] = tool_calls
        self.add_response(message, interaction)

    def add_tool_response(self, content, tool_name, interaction: Interaction, tool_call_id=None):
        message = {"role": "tool", "name": tool_name, "content": content}
        if tool_call_id:
            message["tool_call_id"] = tool_call_id
        self.add_response(message, interaction)

    def clear_history(self, interaction: Interaction):
        data, target_id, target_type = self.db.get_data(
            interaction,
            {"messages": []},
        )
        data["messages"].clear()
        self.db.save_data(data, target_id, target_type)

    async def get_info(self):
        try:
            model = await self.client.models.retrieve(self.basemodel)
        except Exception:
            try:
                models = await self.client.models.list()
                model = next(
                    (m for m in models.data if m.id == self.basemodel),
                    None,
                )
            except Exception as e:
                return {
                    "id": self.basemodel,
                    "error": str(e),
                }

        if model is None:
            return {"id": self.basemodel, "error": "model not found"}

        info = _json_clean(model)
        # keep output compact/stable
        return {
            "id": info.get("id", self.basemodel),
            "owned_by": info.get("owned_by"),
            "created": info.get("created"),
        }
