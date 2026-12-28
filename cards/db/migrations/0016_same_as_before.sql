-- check_not_repeat refuses a version that is the same as an earlier one, but allows it when the clip was held against the rules and nothing had to
-- change (ADR-0034). A constraint can't know the difference.
ALTER TABLE cards.card_versions DROP CONSTRAINT card_versions_card_id_video_sha256_copy_hash_edit_sha256_key;
