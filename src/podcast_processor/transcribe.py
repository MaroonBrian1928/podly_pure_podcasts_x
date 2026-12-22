import bisect
import logging
import math
import shutil
import time
from abc import ABC, abstractmethod
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from groq import Groq

# OpenAI is imported lazily inside OpenAIWhisperTranscriber.__init__ to avoid
# pulling in openai (~566 modules) for runs that use a different transcriber.
from pydantic import BaseModel

from podcast_processor.audio import split_audio
from shared.config import GroqWhisperConfig, RemoteWhisperConfig


def _finite_or_none(value: Any) -> float | None:
    """NaN/inf would serialize as invalid JSON that the Rust writer rejects."""
    if value is None:
        return None
    number = float(value)
    return number if math.isfinite(number) else None


class WordTimestamp(BaseModel):
    word: str
    start: float | None = None
    end: float | None = None
    score: float | None = None


class Segment(BaseModel):
    start: float
    end: float
    text: str
    speaker_label: str | None = None
    words: list[WordTimestamp] | None = None


class SpeakerEmbeddingPayload(BaseModel):
    model: str
    embeddings: dict[str, list[float]]


def serialize_segment_word_timestamps(
    segments: Sequence[Segment],
) -> list[dict[str, Any]] | None:
    payload: list[dict[str, Any]] = []
    for sequence_num, segment in enumerate(segments or []):
        words_payload: list[dict[str, Any]] = []
        for word in segment.words or []:
            if word.start is None or word.end is None:
                continue
            words_payload.append(
                {
                    "word": str(word.word),
                    "start": float(word.start),
                    "end": float(word.end),
                    "score": (float(word.score) if word.score is not None else None),
                }
            )
        if words_payload:
            payload.append(
                {
                    "sequence_num": int(sequence_num),
                    "words": words_payload,
                }
            )
    return payload or None


def load_word_timestamps_by_sequence(
    raw_payload: Any,
) -> dict[int, list[WordTimestamp]]:
    words_by_sequence: dict[int, list[WordTimestamp]] = {}
    if not isinstance(raw_payload, list):
        return words_by_sequence

    for segment_payload in raw_payload:
        if not isinstance(segment_payload, dict):
            continue

        sequence_num = segment_payload.get("sequence_num")
        words = segment_payload.get("words")
        if sequence_num is None or not isinstance(words, list):
            continue

        try:
            sequence_num_int = int(sequence_num)
        except Exception:  # noqa: BLE001
            continue

        parsed_words: list[WordTimestamp] = []
        for word_payload in words:
            try:
                parsed = OpenAIWhisperTranscriber._parse_word(word_payload)
            except Exception:  # noqa: BLE001
                parsed = None
            if parsed is not None:
                parsed_words.append(parsed)

        if parsed_words:
            words_by_sequence[sequence_num_int] = parsed_words

    return words_by_sequence


def merge_segments_with_saved_word_timestamps(
    base_segments: Sequence[Any],
    raw_payload: Any,
) -> list[Segment] | None:
    words_by_sequence = load_word_timestamps_by_sequence(raw_payload)
    if not words_by_sequence:
        return None

    merged_segments: list[Segment] = []
    for fallback_sequence_num, segment in enumerate(base_segments or []):
        sequence_num_raw = getattr(segment, "sequence_num", fallback_sequence_num)
        try:
            sequence_num = int(sequence_num_raw)
        except Exception:  # noqa: BLE001
            sequence_num = fallback_sequence_num

        try:
            start_time = float(segment.start_time)
            end_time = float(segment.end_time)
        except Exception:  # noqa: BLE001
            continue

        merged_segments.append(
            Segment(
                start=start_time,
                end=end_time,
                text=str(getattr(segment, "text", "")),
                speaker_label=getattr(segment, "speaker_label", None),
                words=words_by_sequence.get(sequence_num) or None,
            )
        )

    return merged_segments


ChunkProgressCallback = Callable[[int, int], None]
"""Invoked after each chunk transcription with (chunks_completed, total_chunks).
Used to surface sub-stage progress (e.g. "Transcribing audio (chunk 2/3)")
on the job status without requiring a separate progress channel."""


class Transcriber(ABC):
    @property
    @abstractmethod
    def model_name(self) -> str:
        pass

    @abstractmethod
    def transcribe(
        self,
        audio_file_path: str,
        *,
        include_word_timestamps: bool = False,
        progress_callback: ChunkProgressCallback | None = None,
    ) -> list[Segment]:
        pass


class TestWhisperTranscriber(Transcriber):
    def __init__(self, logger: logging.Logger):
        self.logger = logger

    @property
    def model_name(self) -> str:
        return "test_whisper"

    def transcribe(
        self,
        audio_file_path: str,
        *,
        include_word_timestamps: bool = False,
        progress_callback: ChunkProgressCallback | None = None,
    ) -> list[Segment]:
        del audio_file_path
        del include_word_timestamps
        self.logger.info("Using test whisper")
        # Pretend we did a single chunk so test-mode callers still observe
        # the progress contract.
        if progress_callback is not None:
            progress_callback(1, 1)
        return [
            Segment(start=0, end=1, text="This is a test"),
            Segment(start=1, end=2, text="This is another test"),
        ]


class OpenAIWhisperTranscriber(Transcriber):
    def __init__(self, logger: logging.Logger, config: RemoteWhisperConfig):
        from openai import OpenAI

        self.logger = logger
        self.config = config
        self.last_speaker_embeddings: SpeakerEmbeddingPayload | None = None
        self._last_chunk_speaker_embeddings: SpeakerEmbeddingPayload | None = None

        self.openai_client = OpenAI(
            base_url=config.base_url,
            api_key=config.api_key,
            timeout=config.timeout_sec,
        )

    @property
    def model_name(self) -> str:
        return self.config.model  # e.g. "whisper-1"

    # Whole-file diarization runs far longer than one transcription chunk;
    # ParakeetX allows a speakrs run up to 30 minutes.
    _DIARIZATION_MIN_TIMEOUT_SEC = 1800

    def diarize_with_embeddings(
        self, audio_path: str
    ) -> tuple[list[Segment], SpeakerEmbeddingPayload | None] | None:
        """Speaker turns and embeddings from ParakeetX's diarization-only route.

        Sends the whole file, so speaker labels are consistent across it and no
        speech recognition runs. Returns None when the server has no such
        route, so callers can fall back to a diarized transcription.
        """
        import requests

        url = f"{str(self.config.base_url).rstrip('/')}/audio/diarization"
        with Path(audio_path).open("rb") as handle:
            response = requests.post(
                url,
                headers={"Authorization": f"Bearer {self.config.api_key}"},
                files={"file": (Path(audio_path).name, handle)},
                timeout=max(self.config.timeout_sec, self._DIARIZATION_MIN_TIMEOUT_SEC),
            )
        # 404/405: an older server without the route. 413: the server or a
        # proxy refuses the whole file; chunked transcription still fits.
        if response.status_code in (404, 405, 413):
            self.logger.info(
                "[WHISPER_REMOTE] %s answered %s for whole-file diarization; using chunked transcription",
                self.config.base_url,
                response.status_code,
            )
            return None
        response.raise_for_status()
        data = response.json()
        turns = [
            Segment(
                start=float(turn["start"]),
                end=float(turn["end"]),
                text="",
                speaker_label=str(turn["speaker"]),
            )
            for turn in data.get("diarization") or []
            if isinstance(turn, dict) and turn.get("speaker") is not None
        ]
        return turns, self.extract_speaker_embeddings_from_transcription(
            data, self.logger
        )

    def transcribe(
        self,
        audio_file_path: str,
        *,
        include_word_timestamps: bool = False,
        progress_callback: ChunkProgressCallback | None = None,
    ) -> list[Segment]:
        self.logger.info(
            "[WHISPER_REMOTE] Starting remote whisper transcription for: %s",
            audio_file_path,
        )
        audio_chunk_path = audio_file_path + "_parts"

        chunks = split_audio(
            Path(audio_file_path),
            Path(audio_chunk_path),
            self.config.chunksize_mb * 1024 * 1024,
        )

        total_chunks = len(chunks)
        self.logger.info("[WHISPER_REMOTE] Processing %d chunks", total_chunks)
        all_segments: list[Segment] = []
        self.last_speaker_embeddings = None
        merged_embeddings: dict[str, list[float]] = {}
        merged_speaker_durations: dict[str, float] = {}
        embedding_model: str | None = None
        next_speaker_number = 0
        chunk_results: list[tuple[list[Segment], int, dict[str, list[float]]]] = []

        for idx, chunk in enumerate(chunks):
            chunk_path, offset = chunk
            self.logger.info(
                "[WHISPER_REMOTE] Processing chunk %d/%d: %s",
                idx + 1,
                total_chunks,
                chunk_path,
            )
            self._last_chunk_speaker_embeddings = None
            segments = self.get_segments_for_chunk(
                str(chunk_path),
                include_word_timestamps=include_word_timestamps,
            )
            chunk_payload = self._last_chunk_speaker_embeddings
            if chunk_payload is not None and embedding_model is None:
                embedding_model = chunk_payload.model
            chunk_embeddings = (
                chunk_payload.embeddings
                if chunk_payload is not None and chunk_payload.model == embedding_model
                else {}
            )
            chunk_results.append((segments, offset, chunk_embeddings))
            self.logger.info(
                "[WHISPER_REMOTE] Chunk %d/%d complete: %d segments",
                idx + 1,
                total_chunks,
                len(segments),
            )
            if progress_callback is not None:
                # Best-effort: never let a UI-only progress hook fail the
                # actual transcription.
                try:
                    progress_callback(idx + 1, total_chunks)
                except Exception:
                    self.logger.exception(
                        "[WHISPER_REMOTE] progress_callback raised; ignoring"
                    )

        shutil.rmtree(audio_chunk_path)
        # Without any embeddings no two chunks can be linked, so renumbering
        # would only split a speaker the server labelled consistently.
        has_embeddings = any(embeddings for _, _, embeddings in chunk_results)
        for segments, offset, chunk_embeddings in chunk_results:
            if has_embeddings:
                next_speaker_number = self._reconcile_chunk_speakers(
                    segments,
                    chunk_embeddings,
                    merged_embeddings,
                    merged_speaker_durations,
                    next_speaker_number,
                )
            all_segments.extend(self.add_offset_to_segments(segments, offset))
        if embedding_model is not None and merged_embeddings:
            self.last_speaker_embeddings = SpeakerEmbeddingPayload(
                model=embedding_model,
                embeddings=merged_embeddings,
            )
        self.logger.info(
            "[WHISPER_REMOTE] Transcription complete: %d total segments",
            len(all_segments),
        )
        return all_segments

    @staticmethod
    def _match_chunk_speaker_labels(
        chunk_labels: list[str],
        chunk_embeddings: dict[str, list[float]],
        merged_embeddings: dict[str, list[float]],
    ) -> dict[str, str]:
        """Assign chunk speaker labels to existing episode labels best-first."""
        from podcast_processor.voiceprints import cosine_similarity

        scored_pairs = sorted(
            (
                (score, label, global_label)
                for label in chunk_labels
                if (vec := chunk_embeddings.get(label)) is not None
                for global_label, global_vec in merged_embeddings.items()
                if len(vec) == len(global_vec)
                and (score := cosine_similarity(vec, global_vec)) > 0.80
            ),
            key=lambda item: (-item[0], item[1], item[2]),
        )
        label_map: dict[str, str] = {}
        used_global_labels: set[str] = set()
        for _score, label, global_label in scored_pairs:
            if label not in label_map and global_label not in used_global_labels:
                label_map[label] = global_label
                used_global_labels.add(global_label)
        return label_map

    @staticmethod
    def _reconcile_chunk_speakers(
        segments: list[Segment],
        chunk_embeddings: dict[str, list[float]],
        merged_embeddings: dict[str, list[float]],
        merged_speaker_durations: dict[str, float],
        next_speaker_number: int,
    ) -> int:
        """Map chunk-local diarization labels into episode-wide labels."""
        chunk_durations: dict[str, float] = {}
        for seg in segments:
            if seg.speaker_label:
                chunk_durations[seg.speaker_label] = chunk_durations.get(
                    seg.speaker_label, 0.0
                ) + max(0.0, float(seg.end) - float(seg.start))
        chunk_labels = sorted(chunk_durations)
        label_map = OpenAIWhisperTranscriber._match_chunk_speaker_labels(
            chunk_labels,
            chunk_embeddings,
            merged_embeddings,
        )
        for label in chunk_labels:
            if label not in label_map:
                label_map[label] = f"SPEAKER_{next_speaker_number:02d}"
                next_speaker_number += 1
            vec = chunk_embeddings.get(label)
            mapped_label = label_map[label]
            if vec is not None and chunk_durations[
                label
            ] > merged_speaker_durations.get(mapped_label, -1.0):
                merged_embeddings[mapped_label] = vec
                merged_speaker_durations[mapped_label] = chunk_durations[label]
        for seg in segments:
            if seg.speaker_label in label_map:
                seg.speaker_label = label_map[seg.speaker_label]
        return next_speaker_number

    @staticmethod
    def add_offset_to_segments(
        segments: list[Segment], offset_ms: int
    ) -> list[Segment]:
        offset_sec = float(offset_ms) / 1000.0
        for segment in segments:
            segment.start += offset_sec
            segment.end += offset_sec
            if segment.words:
                for word in segment.words:
                    if word.start is not None:
                        word.start += offset_sec
                    if word.end is not None:
                        word.end += offset_sec

        return segments

    def build_transcription_request_kwargs(
        self,
        audio_file: Any,
        *,
        include_word_timestamps: bool = False,
    ) -> dict[str, Any]:
        request_kwargs: dict[str, Any] = {
            "model": self.config.model,
            "file": audio_file,
            "timestamp_granularities": (
                ["segment", "word"] if include_word_timestamps else ["segment"]
            ),
            "language": self.config.language,
            "response_format": "verbose_json",
        }

        extra_body: dict[str, Any] = {}
        if include_word_timestamps:
            extra_body["align"] = True

        if self.config.diarize:
            extra_body["align"] = True
            extra_body["diarize"] = True
            if self.config.speaker_embeddings:
                extra_body["speaker_embeddings"] = True

        if extra_body:
            request_kwargs["extra_body"] = extra_body

        return request_kwargs

    @staticmethod
    def _get_segment_field(segment: Any, field_name: str) -> Any | None:
        if isinstance(segment, dict):
            return segment.get(field_name)
        return getattr(segment, field_name, None)

    @classmethod
    def _get_word_entries(cls, segment: Any) -> list[Any]:
        words = cls._get_segment_field(segment, "words")
        if isinstance(words, list):
            return words

        word_segments = cls._get_segment_field(segment, "word_segments")
        if isinstance(word_segments, list):
            return word_segments

        return []

    @classmethod
    def _parse_word(cls, word: Any) -> WordTimestamp | None:
        text = cls._get_segment_field(word, "word")
        if text is None:
            return None

        start = cls._get_segment_field(word, "start")
        end = cls._get_segment_field(word, "end")
        score = cls._get_segment_field(word, "score")

        return WordTimestamp(
            word=str(text),
            start=_finite_or_none(start),
            end=_finite_or_none(end),
            score=_finite_or_none(score),
        )

    @classmethod
    def _get_speaker_label(cls, segment: Any) -> str | None:
        for field_name in ("speaker_label", "speaker", "speaker_id"):
            value = cls._get_segment_field(segment, field_name)
            if value is None:
                continue

            speaker_label = str(value).strip()
            if speaker_label:
                return speaker_label

        return None

    @classmethod
    def _parse_segment(cls, segment: Any) -> Segment:
        start = cls._get_segment_field(segment, "start")
        end = cls._get_segment_field(segment, "end")
        text = cls._get_segment_field(segment, "text")

        if start is None or end is None or text is None:
            raise ValueError(
                "Remote transcription segment is missing one of required fields: "
                "start, end, text"
            )

        parsed_words = [
            parsed_word
            for parsed_word in (
                cls._parse_word(word) for word in cls._get_word_entries(segment)
            )
            if parsed_word is not None
        ]

        return Segment(
            start=float(start),
            end=float(end),
            text=str(text),
            speaker_label=cls._get_speaker_label(segment),
            words=parsed_words or None,
        )

    @classmethod
    def extract_segments_from_transcription(cls, transcription: Any) -> list[Segment]:
        segment_payloads: Any | None = None
        if isinstance(transcription, dict):
            segment_payloads = transcription.get("segments")
        else:
            segment_payloads = getattr(transcription, "segments", None)
            if segment_payloads is None and hasattr(transcription, "to_dict"):
                serialized = transcription.to_dict()
                if isinstance(serialized, dict):
                    segment_payloads = serialized.get("segments")

        if segment_payloads is None:
            # Some servers omit segments for silent or music-only chunks; the
            # processor's transcript coverage check decides whether that is ok.
            return []

        if isinstance(segment_payloads, dict):
            nested_segments = segment_payloads.get("segments")
            if nested_segments is None:
                raise ValueError(
                    "Remote transcription segments dict is missing nested 'segments' list"
                )
            segment_payloads = nested_segments

        if not isinstance(segment_payloads, list):
            raise ValueError(
                f"Remote transcription segments must be a list, got {type(segment_payloads).__name__}"
            )

        return [cls._parse_segment(segment) for segment in segment_payloads]

    @staticmethod
    def _extract_top_level_field(transcription: Any, field_name: str) -> Any | None:
        if isinstance(transcription, dict):
            return transcription.get(field_name)
        value = getattr(transcription, field_name, None)
        if value is not None:
            return value
        model_extra = getattr(transcription, "model_extra", None)
        if isinstance(model_extra, dict) and field_name in model_extra:
            return model_extra.get(field_name)
        for serializer_name in ("to_dict", "model_dump"):
            serializer = getattr(transcription, serializer_name, None)
            if callable(serializer):
                try:
                    serialized = serializer()
                except Exception:  # noqa: BLE001
                    continue
                if isinstance(serialized, dict) and field_name in serialized:
                    return serialized.get(field_name)
        return None

    @staticmethod
    def _parse_embedding_vector(raw_vec: Any) -> list[float] | None:
        if not isinstance(raw_vec, (list, tuple)) or not raw_vec:
            return None
        floats: list[float] = []
        sum_sq = 0.0
        for element in raw_vec:
            if isinstance(element, bool) or not isinstance(element, (int, float)):
                return None
            val = float(element)
            if not math.isfinite(val):
                return None
            floats.append(val)
            sum_sq += val * val
        if not math.isfinite(sum_sq) or sum_sq <= 0.0:
            return None
        return floats

    @staticmethod
    def _debug(logger: logging.Logger | None, msg: str, *args: Any) -> None:
        if logger is not None:
            logger.debug(msg, *args)

    @classmethod
    def extract_speaker_embeddings_from_transcription(
        cls,
        transcription: Any,
        logger: logging.Logger | None = None,
    ) -> SpeakerEmbeddingPayload | None:
        raw_embeddings = cls._extract_top_level_field(
            transcription, "speaker_embeddings"
        )
        raw_model = cls._extract_top_level_field(
            transcription, "speaker_embedding_model"
        )
        if raw_embeddings is None:
            if raw_model is not None:
                cls._debug(
                    logger,
                    "[WHISPER_REMOTE] speaker_embedding_model present without speaker_embeddings; ignoring",
                )
            return None

        if not isinstance(raw_embeddings, dict):
            cls._debug(
                logger,
                "[WHISPER_REMOTE] Ignoring malformed speaker_embeddings (expected dict, got %s)",
                type(raw_embeddings).__name__,
            )
            return None

        if not isinstance(raw_model, str) or not raw_model.strip():
            cls._debug(
                logger,
                "[WHISPER_REMOTE] Ignoring speaker_embeddings because speaker_embedding_model is missing or invalid",
            )
            return None

        parsed: dict[str, list[float]] = {}
        for raw_label, raw_vec in raw_embeddings.items():
            if not isinstance(raw_label, str) or not raw_label.strip():
                cls._debug(
                    logger,
                    "[WHISPER_REMOTE] Ignoring speaker embedding with invalid label %r",
                    raw_label,
                )
                continue
            vec = cls._parse_embedding_vector(raw_vec)
            if vec is None:
                cls._debug(
                    logger,
                    "[WHISPER_REMOTE] Ignoring malformed, non-finite, or zero-norm embedding for %r",
                    raw_label,
                )
                continue
            parsed[raw_label.strip()] = vec

        if not parsed:
            cls._debug(
                logger,
                "[WHISPER_REMOTE] No valid speaker embeddings remained after parsing",
            )
            return None

        return SpeakerEmbeddingPayload(model=raw_model.strip(), embeddings=parsed)

    def get_segments_for_chunk(
        self,
        chunk_path: str,
        *,
        include_word_timestamps: bool = False,
    ) -> list[Segment]:
        self._last_chunk_speaker_embeddings = None
        with open(chunk_path, "rb") as f:
            self.logger.info(
                "[WHISPER_API_CALL] Sending chunk to API: %s (timeout=%ds diarize=%s speaker_embeddings=%s include_word_timestamps=%s)",
                chunk_path,
                self.config.timeout_sec,
                self.config.diarize,
                self.config.speaker_embeddings,
                include_word_timestamps,
            )

            transcription = self.openai_client.audio.transcriptions.create(
                **self.build_transcription_request_kwargs(
                    f,
                    include_word_timestamps=include_word_timestamps,
                ),
            )

            self.logger.debug(
                "Got transcription response type: %s",
                type(transcription).__name__,
            )

            segments = self.extract_segments_from_transcription(transcription)
            self._last_chunk_speaker_embeddings = (
                self.extract_speaker_embeddings_from_transcription(
                    transcription,
                    logger=self.logger,
                )
            )

            self.logger.debug("Got %d segments", len(segments))

            return segments


class GroqTranscriptionSegment(BaseModel):
    start: float
    end: float
    text: str
    words: list[WordTimestamp] | None = None


class GroqWhisperTranscriber(Transcriber):
    def __init__(self, logger: logging.Logger, config: GroqWhisperConfig):
        self.logger = logger
        self.config = config
        self.client = Groq(
            api_key=config.api_key,
            max_retries=config.max_retries,
        )

    @property
    def model_name(self) -> str:
        return f"groq_{self.config.model}"

    def transcribe(
        self,
        audio_file_path: str,
        *,
        include_word_timestamps: bool = False,
        progress_callback: ChunkProgressCallback | None = None,
    ) -> list[Segment]:
        self.logger.info(
            "[WHISPER_GROQ] Starting Groq whisper transcription for: %s",
            audio_file_path,
        )
        audio_chunk_path = audio_file_path + "_parts"

        # 12MB seems to cause instability in Groq
        chunks = split_audio(
            Path(audio_file_path), Path(audio_chunk_path), 6 * 1024 * 1024
        )

        total_chunks = len(chunks)
        self.logger.info("[WHISPER_GROQ] Processing %d chunks", total_chunks)
        all_segments: list[GroqTranscriptionSegment] = []

        for idx, chunk in enumerate(chunks):
            chunk_path, offset = chunk
            self.logger.info(
                "[WHISPER_GROQ] Processing chunk %d/%d: %s",
                idx + 1,
                total_chunks,
                chunk_path,
            )
            segments = self.get_segments_for_chunk(
                str(chunk_path), include_word_timestamps=include_word_timestamps
            )
            self.logger.info(
                "[WHISPER_GROQ] Chunk %d/%d complete: %d segments",
                idx + 1,
                total_chunks,
                len(segments),
            )
            all_segments.extend(self.add_offset_to_segments(segments, offset))
            if progress_callback is not None:
                try:
                    progress_callback(idx + 1, total_chunks)
                except Exception:
                    self.logger.exception(
                        "[WHISPER_GROQ] progress_callback raised; ignoring"
                    )

        shutil.rmtree(audio_chunk_path)
        self.logger.info(
            "[WHISPER_GROQ] Transcription complete: %d total segments",
            len(all_segments),
        )
        return self.convert_segments(all_segments)

    @staticmethod
    def convert_segments(segments: list[GroqTranscriptionSegment]) -> list[Segment]:
        return [
            Segment(
                start=seg.start,
                end=seg.end,
                text=seg.text,
                words=seg.words,
            )
            for seg in segments
        ]

    @staticmethod
    def add_offset_to_segments(
        segments: list[GroqTranscriptionSegment], offset_ms: int
    ) -> list[GroqTranscriptionSegment]:
        offset_sec = float(offset_ms) / 1000.0
        for segment in segments:
            segment.start += offset_sec
            segment.end += offset_sec
            # Word timestamps are chunk-relative in the API response, just
            # like segment times — shift them by the same offset.
            for word in segment.words or []:
                if word.start is not None:
                    word.start += offset_sec
                if word.end is not None:
                    word.end += offset_sec

        return segments

    @staticmethod
    def _assign_top_level_words(
        segments: list[Any], top_level_words: list[Any] | None
    ) -> list[list[WordTimestamp]]:
        """Group Groq's word entries by segment.

        Groq returns words as one top-level list next to ``segments`` (segments
        carry no words of their own), so each word goes to the segment that
        contains its start time. A segment's own ``words`` are used when a
        compatible server nests them instead.
        """
        parse = OpenAIWhisperTranscriber._parse_word
        grouped: list[list[WordTimestamp]] = [
            [w for w in (parse(word) for word in seg.get("words") or []) if w]
            for seg in segments
        ]
        if not top_level_words or any(grouped):
            return grouped

        if not segments:
            return grouped

        # A word belongs to the last segment that started at or before it, so
        # overlapping segments, gaps and words past the final segment all land
        # somewhere; words without a start follow the previous word.
        order = sorted(range(len(segments)), key=lambda i: segments[i]["start"])
        starts = [segments[i]["start"] for i in order]
        target = 0
        for raw_word in top_level_words:
            word = parse(raw_word)
            if word is None:
                continue
            if word.start is not None:
                target = order[max(bisect.bisect_right(starts, word.start) - 1, 0)]
            grouped[target].append(word)
        return grouped

    def get_segments_for_chunk(
        self, chunk_path: str, *, include_word_timestamps: bool = False
    ) -> list[GroqTranscriptionSegment]:
        retries = self.config.max_retries if self.config.max_retries is not None else 0
        max_attempts = retries + 1
        for attempt in range(1, max_attempts + 1):
            self.logger.info(
                "[GROQ_API_CALL] Sending chunk to Groq API: %s (attempt %d/%d)",
                chunk_path,
                attempt,
                max_attempts,
            )
            try:
                create_kwargs: dict[str, Any] = {
                    "file": Path(chunk_path),
                    "model": self.config.model,
                    "response_format": "verbose_json",  # Ensure segments are included
                    "language": self.config.language,
                }
                if include_word_timestamps:
                    create_kwargs["timestamp_granularities"] = ["segment", "word"]
                transcription = self.client.audio.transcriptions.create(**create_kwargs)
            except Exception as exc:
                self.logger.warning(
                    "[GROQ_API_CALL] Attempt %d/%d failed for %s: %s",
                    attempt,
                    max_attempts,
                    chunk_path,
                    exc,
                )
                if attempt == max_attempts:
                    raise
                time.sleep(1.5**attempt)
                continue

            self.logger.info(
                "[GROQ_API_CALL] Received response from Groq API for: %s (attempt %d/%d)",
                chunk_path,
                attempt,
                max_attempts,
            )

            # The verbose_json response exposes `segments`, but it isn't on the
            # Groq Transcription type stub, so read it defensively.
            transcription_segments = getattr(transcription, "segments", None)
            if transcription_segments is None:
                # Some servers omit segments for silent or music-only chunks; the
                # processor's transcript coverage check decides whether that is ok.
                self.logger.warning(
                    "[GROQ_API_CALL] No segments found in transcription for %s",
                    chunk_path,
                )
                return []

            top_level_words = getattr(transcription, "words", None)
            words_by_segment = self._assign_top_level_words(
                transcription_segments, top_level_words
            )
            groq_segments = [
                GroqTranscriptionSegment(
                    start=seg["start"],
                    end=seg["end"],
                    text=seg["text"],
                    words=words_by_segment[index] or None,
                )
                for index, seg in enumerate(transcription_segments)
            ]

            self.logger.info(
                "[GROQ_API_CALL] Got %d segments from chunk (attempt %d/%d)",
                len(groq_segments),
                attempt,
                max_attempts,
            )
            return groq_segments

        # unreachable, but satisfies type checker
        return []
