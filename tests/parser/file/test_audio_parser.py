from unittest.mock import MagicMock, patch

import pytest

from docsgpt.parser.file.audio_parser import AudioParser
from docsgpt.parser.file.base_parser import DocumentParseError
from docsgpt.parser.file.bulk import get_default_file_extractor
from docsgpt.stt.upload_limits import AudioFileTooLargeError


def test_audio_init_parser():
    parser = AudioParser()
    assert isinstance(parser._init_parser(), dict)
    assert not parser.parser_config_set
    parser.init_parser()
    assert parser.parser_config_set


@patch("docsgpt.stt.upload_limits.settings")
@patch("docsgpt.parser.file.audio_parser.STTCreator.create_stt")
@patch("docsgpt.parser.file.audio_parser.settings")
def test_audio_parser_transcribes_file(
    mock_settings, mock_create_stt, mock_limit_settings, tmp_path
):
    mock_settings.STT_PROVIDER = "openai"
    mock_settings.STT_LANGUAGE = "en"
    mock_settings.STT_ENABLE_TIMESTAMPS = False
    mock_settings.STT_ENABLE_DIARIZATION = False
    mock_limit_settings.STT_MAX_FILE_SIZE_MB = 25

    mock_stt = MagicMock()
    mock_stt.transcribe.return_value = {"text": "Transcript from audio"}
    mock_create_stt.return_value = mock_stt
    audio_file = tmp_path / "meeting.wav"
    audio_file.write_bytes(b"audio-bytes")

    parser = AudioParser()
    result = parser.parse_file(audio_file)

    assert result == "Transcript from audio"
    mock_create_stt.assert_called_once_with("openai")
    mock_stt.transcribe.assert_called_once_with(
        audio_file,
        language="en",
        timestamps=False,
        diarize=False,
    )


@patch("docsgpt.parser.file.audio_parser.STTCreator.create_stt")
@patch("docsgpt.parser.file.audio_parser.settings")
def test_audio_parser_refuses_when_speech_to_text_is_disabled(
    mock_settings, mock_create_stt, tmp_path
):
    mock_settings.STT_PROVIDER = "none"
    audio_file = tmp_path / "meeting.wav"
    audio_file.write_bytes(b"audio-bytes")

    with pytest.raises(DocumentParseError, match="STT_PROVIDER"):
        AudioParser().parse_file(audio_file)
    mock_create_stt.assert_not_called()


@patch("docsgpt.stt.upload_limits.settings")
def test_audio_parser_rejects_oversized_files(mock_limit_settings, tmp_path):
    mock_limit_settings.STT_MAX_FILE_SIZE_MB = 1

    audio_file = tmp_path / "meeting.wav"
    audio_file.write_bytes(b"x" * (2 * 1024 * 1024))

    parser = AudioParser()

    try:
        parser.parse_file(audio_file)
    except AudioFileTooLargeError as exc:
        assert "exceeds" in str(exc)
    else:
        raise AssertionError("Expected oversized audio file to be rejected")


def test_default_file_extractor_supports_audio_extensions():
    extractor = get_default_file_extractor()

    assert isinstance(extractor[".wav"], AudioParser)
    assert isinstance(extractor[".mp3"], AudioParser)
    assert isinstance(extractor[".m4a"], AudioParser)
    assert isinstance(extractor[".ogg"], AudioParser)
    assert isinstance(extractor[".webm"], AudioParser)


@patch("docsgpt.stt.upload_limits.settings")
@patch("docsgpt.parser.file.audio_parser.STTCreator.create_stt")
@patch("docsgpt.parser.file.audio_parser.settings")
def test_transcript_metadata_is_reset_for_each_file(mock_settings, mock_create_stt, mock_limit_settings, tmp_path):
    # The parser is one shared instance per process (DEFAULT_FILE_EXTRACTOR): a
    # file's segments must not answer for the next file read at that path, nor pile up.
    mock_settings.STT_PROVIDER = "openai"
    mock_limit_settings.STT_MAX_FILE_SIZE_MB = 25
    stt = MagicMock()
    mock_create_stt.return_value = stt
    first, second = tmp_path / "a.wav", tmp_path / "b.wav"
    first.write_bytes(b"audio")
    second.write_bytes(b"audio")
    parser = AudioParser()

    stt.transcribe.return_value = {"text": "one", "segments": [{"start": 0, "end": 1, "text": "one"}]}
    parser.parse_file(first)
    assert parser.get_file_metadata(first)["transcript_segments"]

    stt.transcribe.return_value = {"text": "two", "language": "en"}
    parser.parse_file(second)
    assert parser.get_file_metadata(second) == {"parse_engine": "stt", "transcript_language": "en"}
    assert parser.get_file_metadata(first) == {}

    stt.transcribe.side_effect = RuntimeError("provider down")
    with pytest.raises(RuntimeError):
        parser.parse_file(second)
    assert parser.get_file_metadata(second) == {}


@patch("docsgpt.stt.upload_limits.settings")
@patch("docsgpt.parser.file.audio_parser.STTCreator.create_stt")
@patch("docsgpt.parser.file.audio_parser.settings")
def test_interleaved_parses_keep_each_files_metadata(mock_settings, mock_create_stt, mock_limit_settings, tmp_path):
    # Threaded parse pools share the one instance: B's parse landing between A's
    # parse and A's metadata read must not wipe A's transcript metadata.
    mock_settings.STT_PROVIDER = "openai"
    mock_limit_settings.STT_MAX_FILE_SIZE_MB = 25
    stt = MagicMock()
    stt.transcribe.side_effect = lambda f, **kw: {"text": f.name, "language": f.stem}
    mock_create_stt.return_value = stt
    first, second = tmp_path / "a.wav", tmp_path / "b.wav"
    first.write_bytes(b"audio")
    second.write_bytes(b"audio")
    parser = AudioParser()

    parser.parse_file(first)
    parser.parse_file(second)

    assert parser.get_file_metadata(first) == {"parse_engine": "stt", "transcript_language": "a"}
    assert parser.get_file_metadata(second) == {"parse_engine": "stt", "transcript_language": "b"}
    # A read hands the entry over, so nothing piles up on the shared instance.
    assert parser._transcript_metadata == {}
