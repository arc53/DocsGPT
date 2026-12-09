from pathlib import Path
from typing import Dict, Union

from docsgpt.core.settings import settings
from docsgpt.parser.file.base_parser import BaseParser, DocumentParseError
from docsgpt.stt.stt_creator import STTCreator
from docsgpt.stt.upload_limits import enforce_audio_file_size_limit


class AudioParser(BaseParser):
    def __init__(self, parser_config=None):
        super().__init__(parser_config=parser_config)
        # Transcript metadata by path, until ``get_file_metadata`` hands it
        # over. One instance reads every audio file of a process
        # (``DEFAULT_FILE_EXTRACTOR``), threaded pools included, so a parse
        # clears only its own path's entry -- a failed read leaves none behind
        # for it, and another file's parse in between keeps its own -- and the
        # read removes it, so nothing piles up.
        self._transcript_metadata: Dict[str, Dict] = {}

    def _init_parser(self) -> Dict:
        return {}

    def parse_file(self, file: Path, errors: str = "ignore") -> Union[str, list[str]]:
        _ = errors
        self._transcript_metadata.pop(str(file), None)
        if not STTCreator.is_enabled(settings.STT_PROVIDER):
            raise DocumentParseError(
                f"{file.name}: audio files need speech-to-text, which is disabled (STT_PROVIDER=none)."
            )
        try:
            enforce_audio_file_size_limit(file.stat().st_size)
        except OSError:
            pass
        stt = STTCreator.create_stt(settings.STT_PROVIDER)
        result = stt.transcribe(
            file,
            language=settings.STT_LANGUAGE,
            timestamps=settings.STT_ENABLE_TIMESTAMPS,
            diarize=settings.STT_ENABLE_DIARIZATION,
        )

        transcript_metadata = {
            # The speech-to-text provider is what produced the text.
            "parse_engine": result.get("provider") or "stt",
            "transcript_duration_s": result.get("duration_s"),
            "transcript_language": result.get("language"),
            "transcript_provider": result.get("provider"),
        }
        if result.get("segments"):
            transcript_metadata["transcript_segments"] = result["segments"]

        self._transcript_metadata[str(file)] = {
            key: value
            for key, value in transcript_metadata.items()
            if value not in (None, [], {})
        }
        return result.get("text", "")

    def get_file_metadata(self, file: Path) -> Dict:
        return self._transcript_metadata.pop(str(file), {})
