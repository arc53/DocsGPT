from pathlib import Path
from unittest.mock import patch, MagicMock, mock_open

import pytest
import requests

from docsgpt.parser.file.base_parser import DocumentParseError, TransientParseError
from docsgpt.parser.file.image_parser import ImageParser


def test_image_init_parser():
    parser = ImageParser()
    assert isinstance(parser._init_parser(), dict)
    assert not parser.parser_config_set
    parser.init_parser()
    assert parser.parser_config_set


@patch("docsgpt.parser.file.image_parser.settings")
def test_image_parser_remote_true(mock_settings):
    mock_settings.PARSE_IMAGE_REMOTE = True
    parser = ImageParser()

    mock_response = MagicMock()
    mock_response.json.return_value = {"markdown": "# From Image"}

    with patch("docsgpt.parser.file.image_parser.requests.post", return_value=mock_response) as mock_post:
        with patch("builtins.open", mock_open()):
            result = parser.parse_file(Path("img.png"))

    assert result == "# From Image"
    mock_post.assert_called_once()


@patch("docsgpt.parser.file.image_parser.settings")
def test_image_parser_remote_false(mock_settings):
    mock_settings.PARSE_IMAGE_REMOTE = False
    parser = ImageParser()

    with patch("docsgpt.parser.file.image_parser.requests.post") as mock_post:
        result = parser.parse_file(Path("img.png"))

    assert result == ""
    mock_post.assert_not_called()


@patch("docsgpt.parser.file.image_parser.settings")
def test_image_parser_remote_http_500_raises_transient_parse_error(mock_settings):
    mock_settings.PARSE_IMAGE_REMOTE = True
    parser = ImageParser()

    http_error = requests.HTTPError("500 Server Error")
    http_error.response = MagicMock(status_code=500)
    mock_response = MagicMock()
    mock_response.raise_for_status.side_effect = http_error
    mock_response.json.return_value = {"markdown": "upstream error text"}

    with patch("docsgpt.parser.file.image_parser.requests.post", return_value=mock_response):
        with patch("builtins.open", mock_open()):
            with pytest.raises(TransientParseError):
                parser.parse_file(Path("img.png"))
    mock_response.raise_for_status.assert_called_once()


@patch("docsgpt.parser.file.image_parser.settings")
def test_image_parser_remote_timeout_raises_transient_parse_error(mock_settings):
    mock_settings.PARSE_IMAGE_REMOTE = True
    parser = ImageParser()

    with patch(
        "docsgpt.parser.file.image_parser.requests.post",
        side_effect=requests.Timeout("request timed out"),
    ):
        with patch("builtins.open", mock_open()):
            with pytest.raises(TransientParseError):
                parser.parse_file(Path("img.png"))


@patch("docsgpt.parser.file.image_parser.settings")
def test_image_parser_remote_http_400_raises_document_parse_error(mock_settings):
    mock_settings.PARSE_IMAGE_REMOTE = True
    parser = ImageParser()

    http_error = requests.HTTPError("400 Client Error")
    http_error.response = MagicMock(status_code=400)
    mock_response = MagicMock()
    mock_response.raise_for_status.side_effect = http_error
    mock_response.json.return_value = {"markdown": "upstream error text"}

    with patch("docsgpt.parser.file.image_parser.requests.post", return_value=mock_response):
        with patch("builtins.open", mock_open()):
            with pytest.raises(DocumentParseError) as exc_info:
                parser.parse_file(Path("img.png"))
    assert type(exc_info.value) is DocumentParseError
    mock_response.raise_for_status.assert_called_once()


@patch("docsgpt.parser.file.image_parser.settings")
def test_image_parser_remote_non_json_raises_document_parse_error(mock_settings):
    mock_settings.PARSE_IMAGE_REMOTE = True
    parser = ImageParser()

    mock_response = MagicMock()
    mock_response.json.side_effect = ValueError("Expecting value")

    with patch("docsgpt.parser.file.image_parser.requests.post", return_value=mock_response):
        with patch("builtins.open", mock_open()):
            with pytest.raises(DocumentParseError) as exc_info:
                parser.parse_file(Path("img.png"))
    assert type(exc_info.value) is DocumentParseError


@patch("docsgpt.parser.file.image_parser.settings")
def test_image_parser_remote_missing_markdown_raises_document_parse_error(mock_settings):
    mock_settings.PARSE_IMAGE_REMOTE = True
    parser = ImageParser()

    mock_response = MagicMock()
    mock_response.json.return_value = {"error": "upstream failed"}

    with patch("docsgpt.parser.file.image_parser.requests.post", return_value=mock_response):
        with patch("builtins.open", mock_open()):
            with pytest.raises(DocumentParseError) as exc_info:
                parser.parse_file(Path("img.png"))
    assert type(exc_info.value) is DocumentParseError

