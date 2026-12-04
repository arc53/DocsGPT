import logging

import requests

from docsgpt.agents.tools.action_contracts import contract, obj, scalar, with_contracts
from docsgpt.agents.tools.base import Tool

logger = logging.getLogger(__name__)


class TelegramTool(Tool):
    """
    Telegram Bot
    A flexible Telegram tool for performing various actions (e.g., sending messages, images).
    Requires a bot token; a default chat ID set on the connection is used when no chat is named
    """

    def __init__(self, config):
        self.config = config
        self.token = config.get("token", "")
        self.default_chat_id = config.get("chat_id") or None

    def _no_chat(self):
        return {
            "status": "error",
            "error": (
                "No chat to send to. Name a chat_id, or set a default chat ID on the Telegram "
                "connection in Settings > Connectors."
            ),
        }

    @staticmethod
    def _result(response, sent_message):
        """``sent_message`` on success; on failure an error carrying Telegram's reason."""
        if 200 <= response.status_code < 300:
            return {"status_code": response.status_code, "message": sent_message}
        try:
            description = response.json().get("description")
        except (ValueError, AttributeError):
            description = None
        return {
            "status": "error",
            "status_code": response.status_code,
            "error": f"Telegram refused the request (HTTP {response.status_code}): "
            f"{description or 'no reason given'}",
        }

    def execute_action(self, action_name, **kwargs):
        actions = {
            "telegram_send_message": self._send_message,
            "telegram_send_image": self._send_image,
        }
        if action_name not in actions:
            raise ValueError(f"Unknown action: {action_name}")
        return actions[action_name](**kwargs)

    def _send_message(self, text, chat_id=None):
        chat_id = chat_id or self.default_chat_id
        if not chat_id:
            return self._no_chat()
        logger.debug("Sending Telegram message to chat_id=%s", chat_id)
        url = f"https://api.telegram.org/bot{self.token}/sendMessage"
        payload = {"chat_id": chat_id, "text": text}
        response = requests.post(url, data=payload, timeout=100)
        return self._result(response, "Message sent")

    def _send_image(self, image_url, chat_id=None):
        chat_id = chat_id or self.default_chat_id
        if not chat_id:
            return self._no_chat()
        logger.debug("Sending Telegram image to chat_id=%s", chat_id)
        url = f"https://api.telegram.org/bot{self.token}/sendPhoto"
        payload = {"chat_id": chat_id, "photo": image_url}
        response = requests.post(url, data=payload, timeout=100)
        return self._result(response, "Image sent")

    action_contracts = {
        "telegram_send_message": contract(
            obj(
                {
                    "status_code": scalar(["integer", "null"], "HTTP status of the send, when it was attempted."),
                    "message": scalar("string", "Only on success."),
                    "status": scalar("string", "'error' when nothing was sent.", enum=["error"]),
                    "error": scalar("string", "Why nothing was sent."),
                }
            ),
            read_only=False,
        ),
        "telegram_send_image": contract(
            obj(
                {
                    "status_code": scalar(["integer", "null"], "HTTP status of the send, when it was attempted."),
                    "message": scalar("string", "Only on success."),
                    "status": scalar("string", "'error' when nothing was sent.", enum=["error"]),
                    "error": scalar("string", "Why nothing was sent."),
                }
            ),
            read_only=False,
        ),
    }

    def get_actions_metadata(self):
        actions = [
            {
                "name": "telegram_send_message",
                "access": "write",
                "description": (
                    "Send a text message to the configured Telegram chat via "
                    "the bot. Compose the final message text before sending."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "text": {
                            "type": "string",
                            "description": "Text to send in the notification",
                        },
                        "chat_id": {
                            "type": "string",
                            "description": "Chat ID to send the notification to",
                        },
                    },
                    "required": ["text"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "telegram_send_image",
                "access": "write",
                "description": (
                    "Send an image to the configured Telegram chat. Requires "
                    "a publicly accessible image URL."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "image_url": {
                            "type": "string",
                            "description": "URL of the image to send",
                        },
                        "chat_id": {
                            "type": "string",
                            "description": "Chat ID to send the image to",
                        },
                    },
                    "required": ["image_url"],
                    "additionalProperties": False,
                },
            },
        ]
        return with_contracts(actions, self.action_contracts)

    def get_config_requirements(self):
        return {
            "token": {
                "type": "string",
                "label": "Bot Token",
                "description": "Telegram bot token for authentication",
                "required": True,
                "secret": True,
                "order": 1,
            },
        }
