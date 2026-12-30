-- Cross-schema and other foreign keys for the mapped source tables.

ALTER TABLE identity.users ADD CONSTRAINT fk_users_avatar_media_id_media_assets
    FOREIGN KEY (avatar_media_id) REFERENCES media.media_assets (id) DEFERRABLE;

ALTER TABLE identity.users ADD CONSTRAINT fk_users_last_expedition_id_expeditions
    FOREIGN KEY (last_expedition_id) REFERENCES expeditions.expeditions (id) ON DELETE SET NULL DEFERRABLE;

ALTER TABLE expeditions.stages ADD CONSTRAINT fk_intake_stages_intake_id_intakes
    FOREIGN KEY (expedition_id) REFERENCES expeditions.expeditions (id) ON DELETE CASCADE DEFERRABLE;

ALTER TABLE expeditions.stages ADD CONSTRAINT fk_intake_stages_task_id_tasks
    FOREIGN KEY (task_id) REFERENCES tasks.tasks (id) ON DELETE SET NULL DEFERRABLE;

ALTER TABLE expeditions.expedition_locks ADD CONSTRAINT fk_expedition_locks_participant_id_participants
    FOREIGN KEY (participant_id) REFERENCES expeditions.participants (membership_id) ON DELETE CASCADE DEFERRABLE;

ALTER TABLE expeditions.calendar_events ADD CONSTRAINT fk_calendar_events_created_by_users
    FOREIGN KEY (created_by) REFERENCES identity.users (id) DEFERRABLE;

ALTER TABLE expeditions.calendar_events ADD CONSTRAINT fk_calendar_events_intake_id_intakes
    FOREIGN KEY (expedition_id) REFERENCES expeditions.expeditions (id) DEFERRABLE;

ALTER TABLE expeditions.calendar_events ADD CONSTRAINT fk_calendar_events_room_id_rooms
    FOREIGN KEY (room_id) REFERENCES communications.rooms (id) DEFERRABLE;

ALTER TABLE expeditions.calendar_events ADD CONSTRAINT fk_calendar_events_task_id_tasks
    FOREIGN KEY (task_id) REFERENCES tasks.tasks (id) DEFERRABLE;

ALTER TABLE expeditions.calendar_event_plans ADD CONSTRAINT fk_calendar_event_plans_object_scope
    FOREIGN KEY (calendar_event_id, expedition_id) REFERENCES expeditions.calendar_events (id, expedition_id) DEFERRABLE;

ALTER TABLE expeditions.calendar_event_plans ADD CONSTRAINT fk_calendar_event_plans_plan_scope
    FOREIGN KEY (plan_id, expedition_id) REFERENCES commerce.plans (id, expedition_id) DEFERRABLE;

ALTER TABLE expeditions.survey_responses ADD CONSTRAINT fk_survey_responses_participant_id_participants
    FOREIGN KEY (participant_id) REFERENCES expeditions.participants (membership_id) ON DELETE CASCADE DEFERRABLE;

ALTER TABLE commerce.plans ADD CONSTRAINT fk_plans_expedition_id_expeditions
    FOREIGN KEY (expedition_id) REFERENCES expeditions.expeditions (id) DEFERRABLE;

ALTER TABLE commerce.intake_applications ADD CONSTRAINT fk_intake_applications_intake_id_intakes
    FOREIGN KEY (expedition_id) REFERENCES expeditions.expeditions (id) DEFERRABLE;

ALTER TABLE commerce.intake_applications ADD CONSTRAINT fk_intake_applications_user_id_users
    FOREIGN KEY (user_id) REFERENCES identity.users (id) DEFERRABLE;

ALTER TABLE commerce.intake_applications ADD CONSTRAINT fk_intake_applications_plan_scope
    FOREIGN KEY (plan_id, expedition_id) REFERENCES commerce.plans (id, expedition_id) DEFERRABLE;

ALTER TABLE tasks.tasks ADD CONSTRAINT fk_tasks_created_by_users
    FOREIGN KEY (created_by) REFERENCES identity.users (id) DEFERRABLE;

ALTER TABLE tasks.tasks ADD CONSTRAINT fk_tasks_kb_item_id_kb_items
    FOREIGN KEY (kb_item_id) REFERENCES knowledge.kb_items (id) DEFERRABLE;

ALTER TABLE tasks.tasks ADD CONSTRAINT fk_tasks_pair_id_task_pairs
    FOREIGN KEY (pair_id) REFERENCES tasks.task_pairs (id) DEFERRABLE;

ALTER TABLE tasks.tasks ADD CONSTRAINT fk_tasks_playlist_id_playlists
    FOREIGN KEY (playlist_id) REFERENCES media.playlists (id) DEFERRABLE;

ALTER TABLE tasks.tasks ADD CONSTRAINT fk_tasks_source_task_id_tasks
    FOREIGN KEY (source_task_id) REFERENCES tasks.tasks (id) DEFERRABLE;

ALTER TABLE tasks.tasks ADD CONSTRAINT tasks_intake_id_fkey
    FOREIGN KEY (expedition_id) REFERENCES expeditions.expeditions (id) DEFERRABLE;

ALTER TABLE tasks.task_plans ADD CONSTRAINT fk_task_plans_object_scope
    FOREIGN KEY (task_id, expedition_id) REFERENCES tasks.tasks (id, expedition_id) DEFERRABLE;

ALTER TABLE tasks.task_plans ADD CONSTRAINT fk_task_plans_plan_scope
    FOREIGN KEY (plan_id, expedition_id) REFERENCES commerce.plans (id, expedition_id) DEFERRABLE;

ALTER TABLE tasks.task_media ADD CONSTRAINT fk_task_media_media_asset_id_media_assets
    FOREIGN KEY (media_asset_id) REFERENCES media.media_assets (id) DEFERRABLE;

ALTER TABLE tasks.task_media ADD CONSTRAINT fk_task_media_task_id_tasks
    FOREIGN KEY (task_id) REFERENCES tasks.tasks (id) DEFERRABLE;

ALTER TABLE tasks.task_assignments ADD CONSTRAINT fk_task_assignments_participant_id_participants
    FOREIGN KEY (participant_id) REFERENCES expeditions.participants (membership_id) ON DELETE CASCADE DEFERRABLE;

ALTER TABLE tasks.task_assignments ADD CONSTRAINT fk_task_assignments_object_scope
    FOREIGN KEY (task_id, expedition_id) REFERENCES tasks.tasks (id, expedition_id) DEFERRABLE;

ALTER TABLE tasks.task_assignments ADD CONSTRAINT fk_task_assignments_participant_scope
    FOREIGN KEY (participant_id, expedition_id) REFERENCES expeditions.memberships (id, expedition_id) DEFERRABLE;

ALTER TABLE tasks.task_submissions ADD CONSTRAINT fk_task_submissions_assignment_id_task_assignments
    FOREIGN KEY (assignment_id) REFERENCES tasks.task_assignments (id) DEFERRABLE;

ALTER TABLE tasks.task_submission_media ADD CONSTRAINT fk_task_submission_media_media_asset_id_media_assets
    FOREIGN KEY (media_asset_id) REFERENCES media.media_assets (id) DEFERRABLE;

ALTER TABLE tasks.task_submission_media ADD CONSTRAINT fk_task_submission_media_submission_id_task_submissions
    FOREIGN KEY (submission_id) REFERENCES tasks.task_submissions (id) DEFERRABLE;

ALTER TABLE tasks.task_comments ADD CONSTRAINT fk_task_comments_author_id_users
    FOREIGN KEY (author_id) REFERENCES identity.users (id) DEFERRABLE;

ALTER TABLE tasks.task_comments ADD CONSTRAINT fk_task_comments_submission_id_task_submissions
    FOREIGN KEY (submission_id) REFERENCES tasks.task_submissions (id) DEFERRABLE;

ALTER TABLE tasks.task_pairs ADD CONSTRAINT fk_task_pairs_meeting_organizer_id_users
    FOREIGN KEY (meeting_organizer_id) REFERENCES identity.users (id) DEFERRABLE;

ALTER TABLE tasks.task_pairs ADD CONSTRAINT fk_task_pairs_object_scope
    FOREIGN KEY (task_id, expedition_id) REFERENCES tasks.tasks (id, expedition_id) DEFERRABLE;

ALTER TABLE tasks.task_pair_members ADD CONSTRAINT fk_task_pair_members_participant_id_participants
    FOREIGN KEY (participant_id) REFERENCES expeditions.participants (membership_id) ON DELETE CASCADE DEFERRABLE;

ALTER TABLE tasks.task_pair_members ADD CONSTRAINT fk_task_pair_members_participant_scope
    FOREIGN KEY (participant_id, expedition_id) REFERENCES expeditions.memberships (id, expedition_id) DEFERRABLE;

ALTER TABLE tasks.task_pair_members ADD CONSTRAINT fk_task_pair_members_pair_scope
    FOREIGN KEY (pair_id, task_id, expedition_id) REFERENCES tasks.task_pairs (id, task_id, expedition_id) DEFERRABLE;

ALTER TABLE journal.journal_programs ADD CONSTRAINT fk_journal_programs_chat_room_id_rooms
    FOREIGN KEY (chat_room_id) REFERENCES communications.rooms (id) DEFERRABLE;

ALTER TABLE journal.journal_programs ADD CONSTRAINT fk_journal_programs_created_by_users
    FOREIGN KEY (created_by) REFERENCES identity.users (id) DEFERRABLE;

ALTER TABLE journal.journal_programs ADD CONSTRAINT fk_journal_programs_expedition_id_expeditions
    FOREIGN KEY (expedition_id) REFERENCES expeditions.expeditions (id) DEFERRABLE;

ALTER TABLE journal.journal_sections ADD CONSTRAINT fk_journal_sections_program_id_journal_programs
    FOREIGN KEY (program_id) REFERENCES journal.journal_programs (id) ON DELETE CASCADE DEFERRABLE;

ALTER TABLE journal.journal_credits ADD CONSTRAINT fk_journal_credits_granted_by_users
    FOREIGN KEY (granted_by) REFERENCES identity.users (id) DEFERRABLE;

ALTER TABLE journal.journal_credits ADD CONSTRAINT fk_journal_credits_participant_id_participants
    FOREIGN KEY (participant_id) REFERENCES expeditions.participants (membership_id) ON DELETE CASCADE DEFERRABLE;

ALTER TABLE journal.journal_pardons ADD CONSTRAINT fk_journal_pardons_participant_id_participants
    FOREIGN KEY (participant_id) REFERENCES expeditions.participants (membership_id) ON DELETE CASCADE DEFERRABLE;

ALTER TABLE knowledge.kb_items ADD CONSTRAINT fk_kb_items_category_id_kb_categories
    FOREIGN KEY (category_id) REFERENCES knowledge.kb_categories (id) DEFERRABLE;

ALTER TABLE knowledge.kb_items ADD CONSTRAINT fk_kb_items_created_by_users
    FOREIGN KEY (created_by) REFERENCES identity.users (id) DEFERRABLE;

ALTER TABLE knowledge.kb_items ADD CONSTRAINT fk_kb_items_playlist_id_playlists
    FOREIGN KEY (playlist_id) REFERENCES media.playlists (id) DEFERRABLE;

ALTER TABLE knowledge.kb_items ADD CONSTRAINT kb_items_intake_id_fkey
    FOREIGN KEY (expedition_id) REFERENCES expeditions.expeditions (id) DEFERRABLE;

ALTER TABLE knowledge.kb_item_plans ADD CONSTRAINT fk_kb_item_plans_object_scope
    FOREIGN KEY (kb_item_id, expedition_id) REFERENCES knowledge.kb_items (id, expedition_id) DEFERRABLE;

ALTER TABLE knowledge.kb_item_plans ADD CONSTRAINT fk_kb_item_plans_plan_scope
    FOREIGN KEY (plan_id, expedition_id) REFERENCES commerce.plans (id, expedition_id) DEFERRABLE;

ALTER TABLE knowledge.kb_item_media ADD CONSTRAINT fk_kb_item_media_kb_item_id_kb_items
    FOREIGN KEY (kb_item_id) REFERENCES knowledge.kb_items (id) DEFERRABLE;

ALTER TABLE knowledge.kb_item_media ADD CONSTRAINT fk_kb_item_media_media_asset_id_media_assets
    FOREIGN KEY (media_asset_id) REFERENCES media.media_assets (id) DEFERRABLE;

ALTER TABLE knowledge.kb_comments ADD CONSTRAINT fk_kb_comments_author_id_users
    FOREIGN KEY (author_id) REFERENCES identity.users (id) DEFERRABLE;

ALTER TABLE knowledge.kb_comments ADD CONSTRAINT fk_kb_comments_kb_item_id_kb_items
    FOREIGN KEY (kb_item_id) REFERENCES knowledge.kb_items (id) DEFERRABLE;

ALTER TABLE knowledge.kb_video_progress ADD CONSTRAINT fk_kb_video_progress_media_asset_id_media_assets
    FOREIGN KEY (media_asset_id) REFERENCES media.media_assets (id) DEFERRABLE;

ALTER TABLE knowledge.kb_video_progress ADD CONSTRAINT fk_kb_video_progress_participant_id_participants
    FOREIGN KEY (participant_id) REFERENCES expeditions.participants (membership_id) ON DELETE CASCADE DEFERRABLE;

ALTER TABLE knowledge.kb_video_progress ADD CONSTRAINT fk_kb_video_progress_object_scope
    FOREIGN KEY (kb_item_id, expedition_id) REFERENCES knowledge.kb_items (id, expedition_id) DEFERRABLE;

ALTER TABLE knowledge.kb_video_progress ADD CONSTRAINT fk_kb_video_progress_participant_scope
    FOREIGN KEY (participant_id, expedition_id) REFERENCES expeditions.memberships (id, expedition_id) DEFERRABLE;

ALTER TABLE communications.rooms ADD CONSTRAINT fk_rooms_avatar_media_id_media_assets
    FOREIGN KEY (avatar_media_id) REFERENCES media.media_assets (id) DEFERRABLE;

ALTER TABLE communications.rooms ADD CONSTRAINT fk_rooms_created_by_users
    FOREIGN KEY (created_by) REFERENCES identity.users (id) DEFERRABLE;

ALTER TABLE communications.rooms ADD CONSTRAINT rooms_intake_id_fkey
    FOREIGN KEY (expedition_id) REFERENCES expeditions.expeditions (id) DEFERRABLE;

ALTER TABLE communications.room_plans ADD CONSTRAINT fk_room_plans_object_scope
    FOREIGN KEY (room_id, expedition_id) REFERENCES communications.rooms (id, expedition_id) DEFERRABLE;

ALTER TABLE communications.room_plans ADD CONSTRAINT fk_room_plans_plan_scope
    FOREIGN KEY (plan_id, expedition_id) REFERENCES commerce.plans (id, expedition_id) DEFERRABLE;

ALTER TABLE communications.room_members ADD CONSTRAINT fk_room_members_last_read_message_id_messages
    FOREIGN KEY (last_read_message_id) REFERENCES communications.messages (id) DEFERRABLE;

ALTER TABLE communications.room_members ADD CONSTRAINT fk_room_members_room_id_rooms
    FOREIGN KEY (room_id) REFERENCES communications.rooms (id) DEFERRABLE;

ALTER TABLE communications.room_members ADD CONSTRAINT fk_room_members_user_id_users
    FOREIGN KEY (user_id) REFERENCES identity.users (id) DEFERRABLE;

ALTER TABLE communications.messages ADD CONSTRAINT fk_messages_forwarded_from_sender_id_users
    FOREIGN KEY (forwarded_from_sender_id) REFERENCES identity.users (id) DEFERRABLE;

ALTER TABLE communications.messages ADD CONSTRAINT fk_messages_playlist_id_playlists
    FOREIGN KEY (playlist_id) REFERENCES media.playlists (id) DEFERRABLE;

ALTER TABLE communications.messages ADD CONSTRAINT fk_messages_quoted_message_id_messages
    FOREIGN KEY (quoted_message_id) REFERENCES communications.messages (id) DEFERRABLE;

ALTER TABLE communications.messages ADD CONSTRAINT fk_messages_room_id_rooms
    FOREIGN KEY (room_id) REFERENCES communications.rooms (id) DEFERRABLE;

ALTER TABLE communications.messages ADD CONSTRAINT fk_messages_sender_id_users
    FOREIGN KEY (sender_id) REFERENCES identity.users (id) DEFERRABLE;

ALTER TABLE communications.messages ADD CONSTRAINT fk_messages_sticker_id_stickers
    FOREIGN KEY (sticker_id) REFERENCES media.stickers (id) DEFERRABLE;

ALTER TABLE communications.messages ADD CONSTRAINT fk_messages_thread_root_id_messages
    FOREIGN KEY (thread_root_id) REFERENCES communications.messages (id) DEFERRABLE;

ALTER TABLE communications.message_attachments ADD CONSTRAINT fk_message_attachments_media_asset_id_media_assets
    FOREIGN KEY (media_asset_id) REFERENCES media.media_assets (id) DEFERRABLE;

ALTER TABLE communications.message_attachments ADD CONSTRAINT fk_message_attachments_message_id_messages
    FOREIGN KEY (message_id) REFERENCES communications.messages (id) DEFERRABLE;

ALTER TABLE communications.message_refs ADD CONSTRAINT fk_message_refs_message_id_messages
    FOREIGN KEY (message_id) REFERENCES communications.messages (id) ON DELETE CASCADE DEFERRABLE;

ALTER TABLE communications.message_reactions ADD CONSTRAINT fk_message_reactions_message_id_messages
    FOREIGN KEY (message_id) REFERENCES communications.messages (id) DEFERRABLE;

ALTER TABLE communications.message_reactions ADD CONSTRAINT fk_message_reactions_user_id_users
    FOREIGN KEY (user_id) REFERENCES identity.users (id) DEFERRABLE;

ALTER TABLE communications.pinned_messages ADD CONSTRAINT fk_pinned_messages_message_id_messages
    FOREIGN KEY (message_id) REFERENCES communications.messages (id) DEFERRABLE;

ALTER TABLE communications.pinned_messages ADD CONSTRAINT fk_pinned_messages_pinned_by_users
    FOREIGN KEY (pinned_by) REFERENCES identity.users (id) DEFERRABLE;

ALTER TABLE communications.pinned_messages ADD CONSTRAINT fk_pinned_messages_room_id_rooms
    FOREIGN KEY (room_id) REFERENCES communications.rooms (id) DEFERRABLE;

ALTER TABLE communications.room_read_ranges ADD CONSTRAINT fk_room_read_ranges_room_id_rooms
    FOREIGN KEY (room_id) REFERENCES communications.rooms (id) ON DELETE CASCADE DEFERRABLE;

ALTER TABLE communications.room_read_ranges ADD CONSTRAINT fk_room_read_ranges_user_id_users
    FOREIGN KEY (user_id) REFERENCES identity.users (id) ON DELETE CASCADE DEFERRABLE;

ALTER TABLE personal.cabin_entries ADD CONSTRAINT fk_cabin_entries_membership_id_memberships
    FOREIGN KEY (membership_id) REFERENCES expeditions.memberships (id) ON DELETE CASCADE DEFERRABLE;

ALTER TABLE media.media_assets ADD CONSTRAINT fk_media_assets_created_by_users
    FOREIGN KEY (created_by) REFERENCES identity.users (id) DEFERRABLE;

ALTER TABLE media.playlists ADD CONSTRAINT fk_playlists_cover_media_id_media_assets
    FOREIGN KEY (cover_media_id) REFERENCES media.media_assets (id) DEFERRABLE;

ALTER TABLE media.playlists ADD CONSTRAINT fk_playlists_created_by_users
    FOREIGN KEY (created_by) REFERENCES identity.users (id) DEFERRABLE;

ALTER TABLE media.playlist_tracks ADD CONSTRAINT fk_playlist_tracks_media_asset_id_media_assets
    FOREIGN KEY (media_asset_id) REFERENCES media.media_assets (id) DEFERRABLE;

ALTER TABLE media.playlist_tracks ADD CONSTRAINT fk_playlist_tracks_playlist_id_playlists
    FOREIGN KEY (playlist_id) REFERENCES media.playlists (id) ON DELETE CASCADE DEFERRABLE;

ALTER TABLE media.stickerpacks ADD CONSTRAINT fk_stickerpacks_created_by_users
    FOREIGN KEY (created_by) REFERENCES identity.users (id) DEFERRABLE;

ALTER TABLE media.stickers ADD CONSTRAINT fk_stickers_image_media_id_media_assets
    FOREIGN KEY (image_media_id) REFERENCES media.media_assets (id) DEFERRABLE;

ALTER TABLE media.stickers ADD CONSTRAINT fk_stickers_pack_id_stickerpacks
    FOREIGN KEY (pack_id) REFERENCES media.stickerpacks (id) DEFERRABLE;

ALTER TABLE club.torch_settings ADD CONSTRAINT fk_torch_settings_admin_user_id_users
    FOREIGN KEY (admin_user_id) REFERENCES identity.users (id) DEFERRABLE;

ALTER TABLE club.torch_posts ADD CONSTRAINT fk_torch_posts_author_id_users
    FOREIGN KEY (author_id) REFERENCES identity.users (id) DEFERRABLE;

ALTER TABLE platform.notifications ADD CONSTRAINT fk_notifications_actor_id_users
    FOREIGN KEY (actor_id) REFERENCES identity.users (id) DEFERRABLE;

ALTER TABLE platform.notifications ADD CONSTRAINT fk_notifications_message_id_messages
    FOREIGN KEY (message_id) REFERENCES communications.messages (id) DEFERRABLE;

ALTER TABLE platform.notifications ADD CONSTRAINT fk_notifications_room_id_rooms
    FOREIGN KEY (room_id) REFERENCES communications.rooms (id) DEFERRABLE;

ALTER TABLE platform.notifications ADD CONSTRAINT fk_notifications_task_id_tasks
    FOREIGN KEY (task_id) REFERENCES tasks.tasks (id) DEFERRABLE;

ALTER TABLE platform.notifications ADD CONSTRAINT fk_notifications_user_id_users
    FOREIGN KEY (user_id) REFERENCES identity.users (id) DEFERRABLE;

ALTER TABLE platform.notifications ADD CONSTRAINT fk_notifications_expedition_id_expeditions
    FOREIGN KEY (expedition_id) REFERENCES expeditions.expeditions (id) DEFERRABLE;

ALTER TABLE platform.push_subscriptions ADD CONSTRAINT fk_push_subscriptions_user_id_users
    FOREIGN KEY (user_id) REFERENCES identity.users (id) ON DELETE CASCADE DEFERRABLE;

ALTER TABLE platform.feedback ADD CONSTRAINT fk_feedback_user_id_users
    FOREIGN KEY (user_id) REFERENCES identity.users (id) DEFERRABLE;
