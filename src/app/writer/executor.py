import logging
from collections.abc import Callable
from typing import Any

from flask import Flask

from app import models
from app.extensions import db
from app.writer import actions as writer_actions
from app.writer.model_ops import execute_model_command
from app.writer.protocol import WriteCommand, WriteCommandType, WriteResult

logger = logging.getLogger("writer")


def _command_action_name(cmd: WriteCommand) -> str | None:
    if cmd.type != WriteCommandType.ACTION:
        return None
    if not isinstance(cmd.data, dict):
        return None
    action = cmd.data.get("action")
    return action if isinstance(action, str) else None


def _is_dequeue_job_poll(cmd: WriteCommand) -> bool:
    return _command_action_name(cmd) == "dequeue_job"


class CommandExecutor:
    def __init__(self, app: Flask):
        self.app = app
        self.models = self._discover_models()
        self.actions: dict[str, Any] = {}  # Registry for custom actions
        self._register_default_actions()

    def _register_default_actions(self) -> None:
        self.register_action(
            "ensure_active_run", writer_actions.ensure_active_run_action
        )
        self.register_action("dequeue_job", writer_actions.dequeue_job_action)
        self.register_action(
            "cleanup_stale_jobs", writer_actions.cleanup_stale_jobs_action
        )
        self.register_action("clear_all_jobs", writer_actions.clear_all_jobs_action)
        self.register_action(
            "clear_active_jobs", writer_actions.clear_active_jobs_action
        )
        self.register_action(
            "cleanup_missing_audio_paths",
            writer_actions.cleanup_missing_audio_paths_action,
        )
        self.register_action("create_job", writer_actions.create_job_action)
        self.register_action(
            "create_job_if_missing", writer_actions.create_job_if_missing_action
        )
        self.register_action(
            "cancel_existing_jobs", writer_actions.cancel_existing_jobs_action
        )
        self.register_action(
            "update_job_status", writer_actions.update_job_status_action
        )
        self.register_action(
            "update_job_attribution",
            writer_actions.update_job_attribution_action,
        )
        self.register_action("mark_cancelled", writer_actions.mark_cancelled_action)
        self.register_action(
            "mark_classification_parse_error",
            writer_actions.mark_classification_parse_error_action,
        )
        self.register_action(
            "record_ad_windows_count",
            writer_actions.record_ad_windows_count_action,
        )
        self.register_action(
            "mark_auto_retry_attempted",
            writer_actions.mark_auto_retry_attempted_action,
        )
        self.register_action(
            "reassign_pending_jobs", writer_actions.reassign_pending_jobs_action
        )
        self.register_action(
            "dismiss_failed_job", writer_actions.dismiss_failed_job_action
        )
        self.register_action(
            "dismiss_all_failed_jobs", writer_actions.dismiss_all_failed_jobs_action
        )
        self.register_action("refresh_feed", writer_actions.refresh_feed_action)
        self.register_action("add_feed", writer_actions.add_feed_action)
        self.register_action(
            "update_feed_settings", writer_actions.update_feed_settings_action
        )
        self.register_action(
            "clear_post_processing_data",
            writer_actions.clear_post_processing_data_action,
        )
        self.register_action(
            "clear_post_processing_data_keep_transcript",
            writer_actions.clear_post_processing_data_keep_transcript_action,
        )
        self.register_action(
            "cleanup_processed_post", writer_actions.cleanup_processed_post_action
        )
        self.register_action(
            "cleanup_processed_post_files_only",
            writer_actions.cleanup_processed_post_files_only_action,
        )
        self.register_action(
            "cleanup_original_audio_only",
            writer_actions.cleanup_original_audio_only_action,
        )
        self.register_action(
            "prepare_post_for_auto_retry",
            writer_actions.prepare_post_for_auto_retry_action,
        )
        self.register_action(
            "increment_download_count", writer_actions.increment_download_count_action
        )
        self.register_action(
            "set_user_billing_fields", writer_actions.set_user_billing_fields_action
        )
        self.register_action(
            "set_user_billing_by_customer_id",
            writer_actions.set_user_billing_by_customer_id_action,
        )
        self.register_action(
            "ensure_user_feed_membership",
            writer_actions.ensure_user_feed_membership_action,
        )
        self.register_action(
            "remove_user_feed_membership",
            writer_actions.remove_user_feed_membership_action,
        )
        self.register_action(
            "whitelist_latest_post_for_feed",
            writer_actions.whitelist_latest_post_for_feed_action,
        )
        self.register_action(
            "toggle_whitelist_all_for_feed",
            writer_actions.toggle_whitelist_all_for_feed_action,
        )
        self.register_action(
            "whitelist_post",
            writer_actions.whitelist_post_action,
        )
        self.register_action(
            "create_dev_test_feed", writer_actions.create_dev_test_feed_action
        )
        self.register_action(
            "delete_feed_cascade", writer_actions.delete_feed_cascade_action
        )
        self.register_action(
            "update_discord_settings", writer_actions.update_discord_settings_action
        )
        self.register_action(
            "update_combined_config", writer_actions.update_combined_config_action
        )
        self.register_action(
            "create_feed_access_token", writer_actions.create_feed_access_token_action
        )
        self.register_action(
            "touch_feed_access_token", writer_actions.touch_feed_access_token_action
        )
        self.register_action("create_user", writer_actions.create_user_action)
        self.register_action(
            "update_user_password", writer_actions.update_user_password_action
        )
        self.register_action("delete_user", writer_actions.delete_user_action)
        self.register_action("set_user_role", writer_actions.set_user_role_action)
        self.register_action(
            "set_manual_feed_allowance", writer_actions.set_manual_feed_allowance_action
        )
        self.register_action(
            "upsert_discord_user", writer_actions.upsert_discord_user_action
        )

        self.register_action(
            "upsert_model_call", writer_actions.upsert_model_call_action
        )
        self.register_action(
            "delete_model_calls_for_post_by_model_name",
            writer_actions.delete_model_calls_for_post_by_model_name_action,
        )
        self.register_action(
            "upsert_whisper_model_call", writer_actions.upsert_whisper_model_call_action
        )
        self.register_action(
            "replace_transcription", writer_actions.replace_transcription_action
        )
        self.register_action(
            "start_transcription_replace",
            writer_actions.start_transcription_replace_action,
        )
        self.register_action(
            "insert_transcript_segments",
            writer_actions.insert_transcript_segments_action,
        )
        self.register_action(
            "finish_transcription_replace",
            writer_actions.finish_transcription_replace_action,
        )
        self.register_action(
            "finish_transcription_replace_from_artifact",
            writer_actions.finish_transcription_replace_from_artifact_action,
        )
        self.register_action(
            "compress_post_word_timestamps",
            writer_actions.compress_post_word_timestamps_action,
        )
        self.register_action(
            "mark_model_call_failed", writer_actions.mark_model_call_failed_action
        )
        self.register_action(
            "insert_identifications", writer_actions.insert_identifications_action
        )
        self.register_action(
            "replace_identifications", writer_actions.replace_identifications_action
        )
        self.register_action(
            "replace_audio_segments", writer_actions.replace_audio_segments_action
        )
        self.register_action(
            "replace_server_voiceprints",
            writer_actions.replace_server_voiceprints_action,
        )
        self.register_action(
            "upsert_voiceprints_backfill",
            writer_actions.upsert_voiceprints_backfill_action,
        )
        self.register_action(
            "name_speaker_voiceprint",
            writer_actions.name_speaker_voiceprint_action,
        )
        self.register_action(
            "update_voiceprint_matches",
            writer_actions.update_voiceprint_matches_action,
        )
        self.register_action(
            "assign_voiceprints_identity",
            writer_actions.assign_voiceprints_identity_action,
        )
        self.register_action(
            "reject_voiceprint_suggestion",
            writer_actions.reject_voiceprint_suggestion_action,
        )
        self.register_action(
            "rename_speaker_identity",
            writer_actions.rename_speaker_identity_action,
        )
        self.register_action(
            "merge_speaker_identities",
            writer_actions.merge_speaker_identities_action,
        )
        self.register_action(
            "hold_voiceprints",
            writer_actions.hold_voiceprints_action,
        )
        self.register_action(
            "delete_feed_voiceprints",
            writer_actions.delete_feed_voiceprints_action,
        )
        self.register_action(
            "update_user_last_active", writer_actions.update_user_last_active_action
        )

    def _discover_models(self) -> dict[str, Any]:
        """Discover all SQLAlchemy models in app.models"""
        model_map = {}
        for name, obj in vars(models).items():
            if isinstance(obj, type) and issubclass(obj, db.Model) and obj != db.Model:
                model_map[name] = obj
        return model_map

    def register_action(self, name: str, func: Callable[[dict[str, Any]], Any]) -> None:
        self.actions[name] = func

    def process_command(self, cmd: WriteCommand) -> WriteResult:
        with self.app.app_context():
            try:
                action_name = _command_action_name(cmd)
                is_dequeue_poll = _is_dequeue_job_poll(cmd)
                if not is_dequeue_poll:
                    logger.info(
                        "[WRITER] Processing command: id=%s type=%s model=%s action=%s",
                        cmd.id,
                        cmd.type,
                        cmd.model,
                        action_name,
                    )
                if cmd.type == WriteCommandType.TRANSACTION:
                    result = self._handle_transaction(cmd)
                    if result.success:
                        logger.debug(
                            "[WRITER] Committing TRANSACTION command id=%s", cmd.id
                        )
                        db.session.commit()
                    else:
                        logger.debug(
                            "[WRITER] Rolling back TRANSACTION command id=%s", cmd.id
                        )
                        db.session.rollback()
                    return result

                # Single operation
                result = self._execute_single_command(cmd)
                if result.success:
                    # Suppress commit log for empty dequeue_job actions (polling)
                    is_polling_noop = is_dequeue_poll and not result.data

                    if not is_polling_noop:
                        logger.info("[WRITER] Committing single command id=%s", cmd.id)
                    db.session.commit()
                else:
                    logger.info("[WRITER] Rolling back single command id=%s", cmd.id)
                    db.session.rollback()
                return result

            except Exception as e:
                logger.error(
                    "[WRITER] Error processing command id=%s: %s",
                    cmd.id,
                    e,
                    exc_info=True,
                )
                db.session.rollback()
                return WriteResult(cmd.id, False, error=str(e))
            finally:
                self._cleanup_session(cmd.id)

    def _cleanup_session(self, command_id: str) -> None:
        try:
            db.session.expunge_all()
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "[WRITER] Failed to expunge session for command id=%s: %s",
                command_id,
                exc,
            )
        try:
            db.session.remove()
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "[WRITER] Failed to remove session for command id=%s: %s",
                command_id,
                exc,
            )

    def _execute_single_command(self, cmd: WriteCommand) -> WriteResult:
        if cmd.type == WriteCommandType.ACTION:
            return self._handle_action(cmd)

        if not cmd.model or cmd.model not in self.models:
            return WriteResult(cmd.id, False, error=f"Unknown model: {cmd.model}")

        model_cls = self.models[cmd.model]
        if cmd.type in (
            WriteCommandType.CREATE,
            WriteCommandType.UPDATE,
            WriteCommandType.DELETE,
        ):
            return execute_model_command(
                cmd=cmd, model_cls=model_cls, db_session=db.session
            )

        return WriteResult(cmd.id, False, error="Unknown command type")

    def _handle_transaction(self, cmd: WriteCommand) -> WriteResult:
        sub_commands_data = cmd.data.get("commands", [])
        results = []

        try:
            for sub_cmd_data in sub_commands_data:
                if isinstance(sub_cmd_data, dict):
                    sub_cmd = WriteCommand(
                        id=sub_cmd_data.get("id", "sub"),
                        type=WriteCommandType(sub_cmd_data.get("type")),
                        model=sub_cmd_data.get("model"),
                        data=sub_cmd_data.get("data", {}),
                    )
                else:
                    sub_cmd = sub_cmd_data

                res = self._execute_single_command(sub_cmd)
                if not res.success:
                    # Let process_command handle rollback
                    return WriteResult(
                        cmd.id,
                        False,
                        error=f"Transaction failed at {sub_cmd.id}: {res.error}",
                    )
                results.append(res)

            # Let process_command handle commit
            return WriteResult(
                cmd.id,
                True,
                data={
                    "results": [
                        {
                            "command_id": r.command_id,
                            "success": r.success,
                            "data": r.data,
                            "error": r.error,
                        }
                        for r in results
                    ]
                },
            )

        except Exception as e:  # noqa: BLE001
            # Let process_command handle rollback
            return WriteResult(cmd.id, False, error=str(e))

    def _handle_action(self, cmd: WriteCommand) -> WriteResult:
        action_name = cmd.data.get("action")
        if action_name not in self.actions:
            return WriteResult(cmd.id, False, error=f"Unknown action: {action_name}")

        func = self.actions[action_name]
        try:
            result = func(cmd.data.get("params", {}))
            # Commit is handled by process_command
            return WriteResult(cmd.id, True, data=result)
        except Exception as e:
            # Rollback is handled by process_command
            raise e
