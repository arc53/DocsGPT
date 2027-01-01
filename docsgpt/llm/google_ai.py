import base64
import json
import logging
import re

from google import genai
from google.genai import types

from docsgpt.core.settings import settings

from docsgpt.llm.base import BaseLLM, optional_int
from docsgpt.llm.credential_scope import GOOGLE_API_VERSION, GOOGLE_BASE_URL, check_credential_scope
from docsgpt.llm.deadlines import provider_event
from docsgpt.llm.handlers.google import _decode_thought_signature
from docsgpt.llm.tool_images import follow_up_note, native_tool_images, reads_images, tool_result
from docsgpt.storage.storage_creator import StorageCreator


#: Finish reasons of a candidate Gemini stopped under a safety or content policy.
_BLOCKED_FINISH_REASONS = frozenset({"SAFETY", "PROHIBITED_CONTENT", "BLOCKLIST", "SPII", "IMAGE_SAFETY"})


class ContentBlockedError(RuntimeError):
    """Gemini blocked the prompt or the answer under its safety or content policy.

    Carries ``code = "content_filter"``, the code OpenAI-wire providers use for
    the same refusal, so callers can recognise it the same way.
    """

    code = "content_filter"

    def __init__(self, reason: str) -> None:
        super().__init__(f"blocked by the provider's content policy ({reason})")
        self.reason = reason


def _block_reason(response) -> str:
    """Why Gemini blocked a response (the prompt's block reason or a candidate's safety finish), or ""."""
    feedback = getattr(response, "prompt_feedback", None)
    reason = getattr(feedback, "block_reason", None) if feedback is not None else None
    if reason:
        return str(getattr(reason, "name", reason))
    for candidate in getattr(response, "candidates", None) or []:
        finish = getattr(candidate, "finish_reason", None)
        name = str(getattr(finish, "name", finish) or "")
        if name in _BLOCKED_FINISH_REASONS:
            return name
    return ""


def _set_enum(schema: dict, values: list) -> None:
    """Put a JSON schema's ``enum`` values on ``schema``, its converted Gemini form.

    Gemini takes an ``enum`` of non-empty strings, on a STRING only; google-genai
    raises on a non-string value before the request is sent. ``None`` becomes
    ``nullable``, and values Gemini cannot take as an enum are listed in the
    description, so the model still sees them.

    Args:
        schema: The converted schema, changed in place.
        values: The JSON schema's ``enum`` list.
    """
    if None in values:
        schema["nullable"] = True
        values = [value for value in values if value is not None] or values
    if not values:
        return
    if schema.get("type", "STRING") == "STRING" and all(isinstance(value, str) and value for value in values):
        schema["enum"] = values
        return
    allowed = f"Allowed values: {', '.join(json.dumps(value, ensure_ascii=False) for value in values)}."
    schema["description"] = f"{schema['description']} {allowed}" if schema.get("description") else allowed


class GoogleLLM(BaseLLM):
    provider_name = "google"
    structured_output_kwarg = "response_schema"

    def __init__(
        self, api_key=None, user_api_key=None, decoded_token=None, *args, **kwargs
    ):
        super().__init__(decoded_token=decoded_token, *args, **kwargs)
        # ``API_KEY`` is Google's only when LLM_PROVIDER says so.
        self.api_key = (
            api_key
            or settings.GOOGLE_API_KEY
            or (settings.API_KEY if settings.LLM_PROVIDER == "google" else None)
        )
        self.user_api_key = user_api_key
        endpoint = self.base_url or GOOGLE_BASE_URL
        check_credential_scope(self.api_key, endpoint, self.provider_name)

        # Pin the client to the endpoint just checked. Left to itself the SDK
        # takes GOOGLE_GEMINI_BASE_URL, or switches to Vertex AI on
        # GOOGLE_GENAI_USE_VERTEXAI, and sends the key there. The API version
        # is pinned too: google-genai 3 defaults to v1, which lacks the
        # ``-latest`` aliases and some preview models.
        self.client = genai.Client(
            api_key=self.api_key,
            vertexai=False,
            http_options={"base_url": endpoint, "api_version": GOOGLE_API_VERSION},
        )
        self.storage = StorageCreator.get_storage()
        self._last_usage = None
        self._last_usage_claimed = False

    def get_supported_attachment_types(self):
        """
        Return a list of MIME types supported by Google Gemini for file uploads.

        Returns:
            list: List of supported MIME types
        """
        return [
            "application/pdf",
            "image/png",
            "image/jpeg",
            "image/jpg",
            "image/webp",
            "image/gif",
            "application/pdf",
            "image/png",
            "image/jpeg",
            "image/jpg",
            "image/webp",
            "image/gif",
        ]

    def prepare_messages_with_attachments(self, messages, attachments=None):
        """
        Process attachments using Google AI's file API for more efficient handling.

        Args:
            messages (list): List of message dictionaries.
            attachments (list): List of attachment dictionaries with content and metadata.

        Returns:
            list: Messages formatted with file references for Google AI API.
        """
        if not attachments:
            return messages
        prepared_messages = messages.copy()

        # Find the user message to attach files to the last one

        user_message_index = None
        for i in range(len(prepared_messages) - 1, -1, -1):
            if prepared_messages[i].get("role") == "user":
                user_message_index = i
                break
        if user_message_index is None:
            user_message = {"role": "user", "content": []}
            prepared_messages.append(user_message)
            user_message_index = len(prepared_messages) - 1
        if isinstance(prepared_messages[user_message_index].get("content"), str):
            text_content = prepared_messages[user_message_index]["content"]
            prepared_messages[user_message_index]["content"] = [
                {"type": "text", "text": text_content}
            ]
        elif not isinstance(prepared_messages[user_message_index].get("content"), list):
            prepared_messages[user_message_index]["content"] = []
        files = []
        for attachment in attachments:
            mime_type = attachment.get("mime_type")

            if mime_type not in self.get_supported_attachment_types():
                continue
            try:
                # Images go inline as bytes per Google's guidance for
                # requests under 20MB; the Files API can return before
                # the upload reaches ACTIVE state and yield an empty URI.
                if mime_type.startswith("image/"):
                    file_bytes = self._read_attachment_bytes(attachment)
                    files.append(
                        {"file_bytes": file_bytes, "mime_type": mime_type}
                    )
                else:
                    file_uri = self._upload_file_to_google(attachment)
                    if not file_uri:
                        raise ValueError(
                            f"Google Files API returned empty URI for "
                            f"{attachment.get('path', 'unknown')}"
                        )
                    logging.info(
                        f"GoogleLLM: Successfully uploaded file, got URI: {file_uri}"
                    )
                    files.append({"file_uri": file_uri, "mime_type": mime_type})
            except Exception as e:
                logging.error(
                    f"GoogleLLM: Error processing attachment: {e}", exc_info=True
                )
                if "content" in attachment:
                    prepared_messages[user_message_index]["content"].append(
                        {
                            "type": "text",
                            "text": f"[File could not be processed: {attachment.get('path', 'unknown')}]",
                        }
                    )
        if files:
            logging.info(f"GoogleLLM: Adding {len(files)} files to message")
            prepared_messages[user_message_index]["content"].append({"files": files})
        return prepared_messages

    def _upload_file_to_google(self, attachment):
        """
        Upload a file to Google AI and return the file URI.

        Args:
            attachment (dict): Attachment dictionary with path and metadata.

        Returns:
            str: Google AI file URI for the uploaded file.
        """
        # Truthy check, not membership: a poisoned cache row of "" or
        # None must be treated as a miss and trigger a fresh upload.
        if attachment.get("google_file_uri"):
            return attachment["google_file_uri"]
        file_path = attachment.get("path")
        if not file_path:
            raise ValueError("No file path provided in attachment")
        if not self.storage.file_exists(file_path):
            raise FileNotFoundError(f"File not found: {file_path}")
        try:
            file_uri = self.storage.process_file(
                file_path,
                lambda local_path, **kwargs: self.client.files.upload(
                    file=local_path
                ).uri,
            )
            if not file_uri:
                raise ValueError(
                    f"Google Files API upload returned empty URI for {file_path}"
                )

            # Cache the Google file URI on the attachment row so we don't
            # re-upload on the next LLM call. Accept either a PG UUID
            # (``id``) or a legacy Mongo ObjectId (``_id``). Opened per
            # write — this runs mid-LLM-call, so we don't wrap the
            # surrounding generator in a long-lived session.
            attachment_id = attachment.get("id") or attachment.get("_id")
            if attachment_id:
                user_id = None
                decoded = getattr(self, "decoded_token", None)
                if isinstance(decoded, dict):
                    user_id = decoded.get("sub")
                from docsgpt.storage.db.repositories.attachments import (
                    AttachmentsRepository,
                )
                from docsgpt.storage.db.session import db_session

                try:
                    with db_session() as conn:
                        AttachmentsRepository(conn).update_any(
                            str(attachment_id),
                            user_id,
                            {"google_file_uri": file_uri},
                        )
                except Exception as cache_err:
                    logging.warning(
                        f"Failed to cache google_file_uri on attachment {attachment_id}: {cache_err}"
                    )
            return file_uri
        except Exception as e:
            logging.error(f"Error uploading file to Google AI: {e}", exc_info=True)
            raise

    def _read_attachment_bytes(self, attachment):
        """
        Read attachment bytes from storage for inline transmission.

        Args:
            attachment (dict): Attachment dictionary with path and metadata.

        Returns:
            bytes: Raw file bytes.
        """
        if attachment.get("data"):
            # A rendered page (PDF to image) carries its bytes as base64.
            return base64.b64decode(attachment["data"])
        file_path = attachment.get("path")
        if not file_path:
            raise ValueError("No file path provided in attachment")
        if not self.storage.file_exists(file_path):
            raise FileNotFoundError(f"File not found: {file_path}")
        return self.storage.process_file(
            file_path,
            lambda local_path, **kwargs: open(local_path, "rb").read(),
        )

    def _clean_messages_google(self, messages, model=None):
        """
        Convert OpenAI format messages to Google AI format and collect system prompts.

        Returns:
            tuple[list[types.Content], Optional[str]]: cleaned messages and optional
            combined system instruction.
        """
        cleaned_messages = []
        system_instructions = []

        def _extract_system_text(content):
            if isinstance(content, str):
                return content
            if isinstance(content, list):
                parts = []
                for item in content:
                    if (
                        isinstance(item, dict)
                        and "text" in item
                        and item["text"] is not None
                    ):
                        parts.append(item["text"])
                return "\n".join(parts)
            return ""

        import json as _json

        vision = reads_images(self)
        # Gemini 3 takes images inside a function response; earlier models
        # get them in a user turn after the responses.
        native = native_tool_images(
            self, self._takes_function_response_images(model or getattr(self, "model_id", None))
        )
        call_names = {}
        responses = None
        follow_up = []

        def flush_follow_up():
            if follow_up:
                cleaned_messages.append(
                    types.Content(
                        role="user",
                        parts=[
                            types.Part.from_text(text=follow_up_note([label for label, _, _ in follow_up])),
                            *(
                                types.Part.from_bytes(data=base64.b64decode(data), mime_type=mime_type)
                                for _, mime_type, data in follow_up
                            ),
                        ],
                    )
                )
                follow_up.clear()

        for message in messages:
            role = message.get("role")
            content = message.get("content")
            if role != "tool":
                responses = None
                flush_follow_up()

            # Gemini only accepts user/model in the contents list.
            if role == "system":
                sys_text = _extract_system_text(content)
                if sys_text:
                    system_instructions.append(sys_text)
                continue

            if role == "assistant":
                role = "model"

            parts = []

            # Standard format: assistant message with tool_calls array
            msg_tool_calls = message.get("tool_calls")
            if msg_tool_calls and role == "model":
                # Text the model wrote with the calls (a replayed turn that
                # ended on a pause) leads them, ahead of their responses.
                if isinstance(content, str) and content:
                    parts.append(types.Part.from_text(text=content))
                for tc in msg_tool_calls:
                    func = tc.get("function", {})
                    call_names[tc.get("id")] = func.get("name", "")
                    args = func.get("arguments", "{}")
                    if isinstance(args, str):
                        try:
                            args = _json.loads(args)
                        except (_json.JSONDecodeError, TypeError):
                            args = {}
                    cleaned_args = self._remove_null_values(args)
                    thought_sig = _decode_thought_signature(tc.get("thought_signature"))
                    if thought_sig:
                        parts.append(
                            types.Part(
                                functionCall=types.FunctionCall(
                                    name=func.get("name", ""),
                                    args=cleaned_args,
                                ),
                                thoughtSignature=thought_sig,
                            )
                        )
                    else:
                        parts.append(
                            types.Part.from_function_call(
                                name=func.get("name", ""),
                                args=cleaned_args,
                            )
                        )
                if parts:
                    cleaned_messages.append(types.Content(role=role, parts=parts))
                continue

            # Standard format: tool message with tool_call_id
            tool_call_id = message.get("tool_call_id")
            if role == "tool" and tool_call_id is not None:
                result_content, shown = tool_result(message, vision)
                try:
                    result_content = _json.loads(result_content)
                except (_json.JSONDecodeError, TypeError):
                    pass  # Not JSON: the response carries it as text.
                image_parts = None
                if shown and native:
                    image_parts = [
                        types.FunctionResponsePart(
                            inline_data=types.FunctionResponseBlob(
                                mime_type=mime_type, data=base64.b64decode(data), display_name=f"image-{index}"
                            )
                        )
                        for index, (_, mime_type, data) in enumerate(shown, start=1)
                    ]
                else:
                    follow_up.extend(shown)
                part = types.Part.from_function_response(
                    name=call_names.get(tool_call_id) or "tool_result",
                    response={"result": result_content},
                    parts=image_parts,
                )
                # A batch's responses answer its calls together, in one user turn.
                if responses is None:
                    responses = types.Content(role="user", parts=[])
                    cleaned_messages.append(responses)
                responses.parts.append(part)
                continue

            if role == "tool":
                role = "model"

            if role and content is not None:
                if isinstance(content, str):
                    parts = [types.Part.from_text(text=content)]
                elif isinstance(content, list):
                    for item in content:
                        if "text" in item:
                            parts.append(types.Part.from_text(text=item["text"]))
                        elif "function_call" in item:
                            # Legacy format support
                            cleaned_args = self._remove_null_values(
                                item["function_call"]["args"]
                            )
                            if "thought_signature" in item:
                                parts.append(
                                    types.Part(
                                        functionCall=types.FunctionCall(
                                            name=item["function_call"]["name"],
                                            args=cleaned_args,
                                        ),
                                        thoughtSignature=_decode_thought_signature(
                                            item["thought_signature"]
                                        ),
                                    )
                                )
                            else:
                                parts.append(
                                    types.Part.from_function_call(
                                        name=item["function_call"]["name"],
                                        args=cleaned_args,
                                    )
                                )
                        elif "function_response" in item:
                            parts.append(
                                types.Part.from_function_response(
                                    name=item["function_response"]["name"],
                                    response=item["function_response"]["response"],
                                )
                            )
                        elif "files" in item:
                            for file_data in item["files"]:
                                if "file_bytes" in file_data:
                                    parts.append(
                                        types.Part.from_bytes(
                                            data=file_data["file_bytes"],
                                            mime_type=file_data["mime_type"],
                                        )
                                    )
                                elif file_data.get("file_uri"):
                                    parts.append(
                                        types.Part.from_uri(
                                            file_uri=file_data["file_uri"],
                                            mime_type=file_data["mime_type"],
                                        )
                                    )
                                else:
                                    logging.warning(
                                        "GoogleLLM: dropping file part with empty URI and no bytes"
                                    )
                        else:
                            raise ValueError(
                                f"Unexpected content dictionary format:{item}"
                            )
                else:
                    raise ValueError(f"Unexpected content type: {type(content)}")
                if parts:
                    cleaned_messages.append(types.Content(role=role, parts=parts))
        flush_follow_up()
        system_instruction = (
            "\n\n".join(system_instructions) if system_instructions else None
        )
        # Gemini reads turns by position, alternating user and model: a run of
        # same-role turns (function responses followed by their images or by
        # a user message) goes in as one turn.
        merged = []
        for content in cleaned_messages:
            if merged and merged[-1].role == content.role:
                merged[-1] = types.Content(role=content.role, parts=[*merged[-1].parts, *content.parts])
            else:
                merged.append(content)
        return merged, system_instruction

    @staticmethod
    def _takes_function_response_images(model):
        """Whether ``model`` takes images inside a function response (Gemini 3 and later)."""
        match = re.search(r"gemini-(\d+)", str(model or ""))
        return bool(match) and int(match.group(1)) >= 3

    def _clean_schema(self, schema_obj):
        """Convert a JSON schema to the subset Gemini's ``types.Schema`` takes.

        Unsupported keywords are dropped at every depth. ``properties`` maps
        names to schemas, so each value is cleaned and every name kept;
        ``items`` and each ``anyOf``/``oneOf`` branch are cleaned as schemas.
        A JSON-schema type list becomes one type, or an ``anyOf`` of types,
        with ``"null"`` read as ``nullable``. ``required`` keeps only names
        that are in ``properties``. ``enum`` goes through ``_set_enum``.

        Args:
            schema_obj: A JSON schema, or any value inside one.

        Returns:
            The cleaned schema; a non-dict value is returned unchanged.
        """
        if not isinstance(schema_obj, dict):
            return schema_obj
        allowed_fields = {
            "type",
            "description",
            "items",
            "properties",
            "required",
            "pattern",
            "minimum",
            "maximum",
            "nullable",
            "default",
        }

        cleaned = {}
        for key, value in schema_obj.items():
            if key in ("anyOf", "oneOf") and isinstance(value, list):
                branches = [self._clean_schema(branch) for branch in value]
                branches = [branch for branch in branches if branch]
                if branches:
                    cleaned["anyOf"] = cleaned.get("anyOf", []) + branches
            elif key not in allowed_fields:
                continue
            elif key == "type" and isinstance(value, str):
                cleaned[key] = value.upper()
            elif key == "type" and isinstance(value, list):
                types_ = [str(t).upper() for t in value if t != "null"]
                if "null" in value:
                    cleaned["nullable"] = True
                if len(types_) == 1:
                    cleaned["type"] = types_[0]
                elif types_:
                    cleaned["anyOf"] = [{"type": t} for t in types_]
            elif key == "properties" and isinstance(value, dict):
                cleaned[key] = {name: self._clean_schema(sub) for name, sub in value.items()}
            elif key == "required":
                cleaned[key] = value
            elif isinstance(value, dict):
                cleaned[key] = self._clean_schema(value)
            elif isinstance(value, list):
                cleaned[key] = [self._clean_schema(item) for item in value]
            else:
                cleaned[key] = value
        if isinstance(schema_obj.get("enum"), list):
            _set_enum(cleaned, schema_obj["enum"])
        # Validate that required properties actually exist in properties

        if "required" in cleaned and "properties" in cleaned:
            valid_required = []
            properties_keys = set(cleaned["properties"].keys())
            for required_prop in cleaned["required"]:
                if required_prop in properties_keys:
                    valid_required.append(required_prop)
            if valid_required:
                cleaned["required"] = valid_required
            else:
                cleaned.pop("required", None)
        elif "required" in cleaned and "properties" not in cleaned:
            cleaned.pop("required", None)
        return cleaned

    def _clean_tools_format(self, tools_list):
        """Convert OpenAI format tools to Google AI format."""
        genai_tools = []
        for tool_data in tools_list:
            if tool_data["type"] == "function":
                function = tool_data["function"]
                parameters = function["parameters"]
                properties = parameters.get("properties", {})

                if properties:
                    cleaned_properties = {}
                    for k, v in properties.items():
                        cleaned_properties[k] = self._clean_schema(v)
                    genai_function = dict(
                        name=function["name"],
                        description=function["description"],
                        parameters={
                            "type": "OBJECT",
                            "properties": cleaned_properties,
                            "required": (
                                parameters["required"]
                                if "required" in parameters
                                else []
                            ),
                        },
                    )
                else:
                    genai_function = dict(
                        name=function["name"],
                        description=function["description"],
                    )
                genai_tool = types.Tool(function_declarations=[genai_function])
                genai_tools.append(genai_tool)
        return genai_tools

    def _extract_preview_from_message(self, message):
        """Get a short, human-readable preview from the last message."""
        try:
            if hasattr(message, "parts"):
                for part in reversed(message.parts):
                    if getattr(part, "text", None):
                        return part.text
                    function_call = getattr(part, "function_call", None)
                    if function_call:
                        name = getattr(function_call, "name", "") or "function_call"
                        return f"function_call:{name}"
                    function_response = getattr(part, "function_response", None)
                    if function_response:
                        name = (
                            getattr(function_response, "name", "")
                            or "function_response"
                        )
                        return f"function_response:{name}"
            if isinstance(message, dict):
                content = message.get("content")
                if isinstance(content, str):
                    return content
                if isinstance(content, list):
                    for item in reversed(content):
                        if isinstance(item, str):
                            return item
                        if isinstance(item, dict):
                            if item.get("text"):
                                return item["text"]
                            if item.get("function_call"):
                                fn = item["function_call"]
                                if isinstance(fn, dict):
                                    name = fn.get("name") or "function_call"
                                    return f"function_call:{name}"
                                return "function_call"
                            if item.get("function_response"):
                                resp = item["function_response"]
                                if isinstance(resp, dict):
                                    name = resp.get("name") or "function_response"
                                    return f"function_response:{name}"
                                return "function_response"
                if "text" in message and isinstance(message["text"], str):
                    return message["text"]
        except Exception:
            pass
        return str(message)

    def _summarize_messages_for_log(self, messages, preview_chars=20):
        """Return a compact summary for logging to avoid huge payloads."""
        message_count = len(messages) if messages else 0
        last_preview = ""
        if messages:
            last_preview = self._extract_preview_from_message(messages[-1]) or ""
        last_preview = str(last_preview).replace("\n", " ")
        if len(last_preview) > preview_chars:
            last_preview = f"{last_preview[:preview_chars]}..."
        return f"count={message_count}, last='{last_preview}'"

    @staticmethod
    def _get_text_value(part):
        """Get text from both SDK objects and dict-shaped test doubles."""
        if isinstance(part, dict):
            value = part.get("text")
            return value if isinstance(value, str) else ""
        value = getattr(part, "text", None)
        return value if isinstance(value, str) else ""

    @staticmethod
    def _is_thought_part(part):
        """Detect Gemini thinking parts when available."""
        if isinstance(part, dict):
            return bool(part.get("thought"))
        return bool(getattr(part, "thought", False))

    def _record_usage(self, usage_metadata) -> None:
        """Capture Gemini's provider-reported usage for the current call.

        ``prompt_token_count`` already includes cached tokens, while
        ``candidates_token_count`` excludes thinking tokens, which are billed
        as output; both sit in billing-parity bins here. Streaming chunks
        carry cumulative counts, so the latest one wins.
        """
        if usage_metadata is None:
            return
        try:
            prompt = int(getattr(usage_metadata, "prompt_token_count", 0) or 0)
            prompt += int(getattr(usage_metadata, "tool_use_prompt_token_count", 0) or 0)
            completion = int(getattr(usage_metadata, "candidates_token_count", 0) or 0)
            completion += int(getattr(usage_metadata, "thoughts_token_count", 0) or 0)
            cached = optional_int(getattr(usage_metadata, "cached_content_token_count", None))
        except (TypeError, ValueError):
            return
        if not prompt and not completion:
            # A zeroed usage object must not clobber the tiktoken estimate.
            return
        result = {
            "prompt_tokens": prompt,
            "completion_tokens": completion,
            "total_tokens": prompt + completion,
        }
        if cached is not None:
            result["prompt_tokens_details"] = {"cached_tokens": cached}
        self._last_usage = result
        self._last_usage_claimed = False

    def _apply_output_token_cap(self, config, kwargs) -> None:
        """Send ``max_output_tokens`` when the model sets one, lowered to a smaller requested limit."""
        if self._max_output_tokens() is None:
            return
        requested = kwargs.get("max_tokens") or kwargs.get("max_completion_tokens")
        config.max_output_tokens = self._capped_output_tokens(requested)

    def _raw_gen(
        self,
        baseself,
        model,
        messages,
        stream=False,
        tools=None,
        formatting="openai",
        response_schema=None,
        **kwargs,
    ):
        """Generate content using Google AI API without streaming."""
        self._last_usage = None
        system_instruction = None
        if formatting == "openai":
            messages, system_instruction = self._clean_messages_google(messages, model)
        config = types.GenerateContentConfig(
            thinking_config=types.ThinkingConfig(include_thoughts=True),
        )
        if system_instruction:
            config.system_instruction = system_instruction
        self._apply_output_token_cap(config, kwargs)
        if tools:
            cleaned_tools = self._clean_tools_format(tools)
            config.tools = cleaned_tools
        # Add response schema for structured output if provided

        if response_schema:
            config.response_schema = response_schema
            config.response_mime_type = "application/json"
        response = self.client.models.generate_content(
            model=model,
            contents=messages,
            config=config,
        )
        self._record_usage(getattr(response, "usage_metadata", None))

        if tools:
            return response
        text = response.text
        if text is None:
            blocked = _block_reason(response)
            if blocked:
                # A blocked prompt or answer has no text; say why instead of returning None.
                raise ContentBlockedError(blocked)
        return text

    def _raw_gen_stream(
        self,
        baseself,
        model,
        messages,
        stream=True,
        tools=None,
        formatting="openai",
        response_schema=None,
        **kwargs,
    ):
        """Generate content using Google AI API with streaming."""
        self._last_usage = None
        system_instruction = None
        if formatting == "openai":
            messages, system_instruction = self._clean_messages_google(messages, model)
        # include_thoughts surfaces Gemini's thought-summary parts so the
        # same {"type":"thought"} accumulator that DeepSeek uses can
        # capture and persist them. Off by default; thinking itself is
        # already on for Gemini 3.x flash/pro.
        config = types.GenerateContentConfig(
            thinking_config=types.ThinkingConfig(include_thoughts=True),
        )
        if system_instruction:
            config.system_instruction = system_instruction
        self._apply_output_token_cap(config, kwargs)
        if tools:
            cleaned_tools = self._clean_tools_format(tools)
            config.tools = cleaned_tools

        if response_schema:
            config.response_schema = response_schema
            config.response_mime_type = "application/json"
        # Check if we have both tools and file attachments

        has_attachments = False
        for message in messages:
            parts = getattr(message, "parts", None) or []
            for part in parts:
                if hasattr(part, "file_data") and part.file_data is not None:
                    has_attachments = True
                    break
            if has_attachments:
                break
        messages_summary = self._summarize_messages_for_log(messages)
        logging.info(
            "GoogleLLM: Starting stream generation. Model: %s, Messages: %s, Has attachments: %s",
            model,
            messages_summary,
            has_attachments,
        )

        self._last_finish_reason = None
        response = self.client.models.generate_content_stream(
            model=model,
            contents=messages,
            config=config,
        )

        try:
            for chunk in response:
                provider_event()
                self._record_usage(getattr(chunk, "usage_metadata", None))
                if hasattr(chunk, "candidates") and chunk.candidates:
                    for candidate in chunk.candidates:
                        self._note_finish_reason(candidate)
                        if candidate.content and candidate.content.parts:
                            for part in candidate.content.parts:
                                if part.function_call:
                                    yield part
                                    continue

                                part_text = self._get_text_value(part)
                                if not part_text:
                                    continue

                                if self._is_thought_part(part):
                                    yield {"type": "thought", "thought": part_text}
                                else:
                                    yield part_text
                elif hasattr(chunk, "text"):
                    chunk_text = self._get_text_value(chunk)
                    if chunk_text:
                        if self._is_thought_part(chunk):
                            yield {"type": "thought", "thought": chunk_text}
                        else:
                            yield chunk_text
        except Exception as e:
            logging.error(f"GoogleLLM: Stream error: {e}", exc_info=True)
            raise
        finally:
            if hasattr(response, "close"):
                response.close()

    def _note_finish_reason(self, candidate) -> None:
        """Record a candidate's finish reason in the OpenAI vocabulary the rest of the code reads."""
        finish = getattr(candidate, "finish_reason", None)
        name = str(getattr(finish, "name", finish) or "")
        if name:
            self._last_finish_reason = "length" if name == "MAX_TOKENS" else "stop"

    def _supports_tools(self):
        """Return whether this LLM supports function calling."""
        return True

    def _supports_structured_output(self):
        """Return whether this LLM supports structured JSON output."""
        return True

    def prepare_structured_output_format(self, json_schema, strict=True):
        """Convert JSON schema to Google AI structured output format.

        ``strict`` is accepted for signature parity with the OpenAI provider;
        Google enforces the schema natively via ``response_schema``.
        """
        # Recorded so a cross-provider fallback can re-prepare the raw schema.
        self._structured_output_source = (json_schema, strict) if json_schema else None
        if not json_schema:
            return None
        type_map = {
            "object": "OBJECT",
            "array": "ARRAY",
            "string": "STRING",
            "integer": "INTEGER",
            "number": "NUMBER",
            "boolean": "BOOLEAN",
        }

        def convert(schema):
            if not isinstance(schema, dict):
                return schema
            result = {}
            schema_type = schema.get("type")
            if isinstance(schema_type, list):
                # A JSON-schema type list (``["string", "null"]`` is how OpenAI's
                # strict mode spells an optional field) becomes one type, or an
                # ``anyOf`` of types, with ``"null"`` read as ``nullable``.
                types_ = [t for t in schema_type if t != "null"]
                if "null" in schema_type:
                    result["nullable"] = True
                schema_type = types_[0] if len(types_) == 1 else None
                if len(types_) > 1:
                    result["anyOf"] = [convert({"type": t}) for t in types_]
            if schema_type:
                result["type"] = type_map.get(schema_type.lower(), schema_type.upper())
            for key in [
                "description",
                "nullable",
                "minItems",
                "maxItems",
                "required",
                "propertyOrdering",
            ]:
                if key in schema:
                    result[key] = schema[key]
            if isinstance(schema.get("enum"), list):
                _set_enum(result, schema["enum"])
            if "format" in schema:
                format_value = schema["format"]
                if schema_type == "string":
                    if format_value == "date":
                        result["format"] = "date-time"
                    elif format_value in ["enum", "date-time"]:
                        result["format"] = format_value
                else:
                    result["format"] = format_value
            if "properties" in schema:
                result["properties"] = {
                    k: convert(v) for k, v in schema["properties"].items()
                }
                if "propertyOrdering" not in result and result.get("type") == "OBJECT":
                    result["propertyOrdering"] = list(result["properties"].keys())
            if "items" in schema:
                result["items"] = convert(schema["items"])
            for field in ["anyOf", "oneOf", "allOf"]:
                if field in schema:
                    result[field] = result.get(field, []) + [convert(s) for s in schema[field]]
            return result

        try:
            return convert(json_schema)
        except Exception as e:
            logging.error(
                f"Error preparing structured output format for Google: {e}",
                exc_info=True,
            )
            return None
