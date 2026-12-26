"""pgvector HNSW image-hash index, stored pool sequence_sort_key, functional
UPPER(...) indexes, covering PostVote index, and column-scoped FTS triggers.

All operations are pure DDL (no row DML) so they never conflict with Django's
deferred FK checks inside a migration transaction, and every statement is
reversibly paired.
"""
from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [
        ("booru_core", "0041_performance_indexes"),
    ]

    operations = [
        # 1. pgvector extension + stored bit(64) hash + HNSW Hamming index
        migrations.RunSQL(
            sql="CREATE EXTENSION IF NOT EXISTS vector;",
            reverse_sql=migrations.RunSQL.noop,
        ),
        migrations.RunSQL(
            sql=(
                "ALTER TABLE post "
                "ADD COLUMN IF NOT EXISTS image_hash_bits bit(64) "
                "GENERATED ALWAYS AS (image_hash::bit(64)) STORED;"
            ),
            reverse_sql="ALTER TABLE post DROP COLUMN IF EXISTS image_hash_bits;",
        ),
        migrations.RunSQL(
            sql=(
                "CREATE INDEX IF NOT EXISTS post_image_hash_bits_hnsw_idx "
                "ON post USING hnsw (image_hash_bits bit_hamming_ops) "
                "WHERE status <> 'deleted' AND image_hash_bits IS NOT NULL;"
            ),
            reverse_sql="DROP INDEX IF EXISTS post_image_hash_bits_hnsw_idx;",
        ),
        # 2. Precomputed natural-sort key on pools_posts + partial active index
        migrations.RunSQL(
            sql=(
                "ALTER TABLE pools_posts "
                "ADD COLUMN IF NOT EXISTS sequence_sort_key text "
                "GENERATED ALWAYS AS ("
                "  CASE WHEN sequence ~ '^[0-9]+$' "
                "  THEN ('0' || lpad(sequence, 18, '0')) "
                "  ELSE ('1' || sequence) END"
                ") STORED;"
            ),
            reverse_sql="ALTER TABLE pools_posts DROP COLUMN IF EXISTS sequence_sort_key;",
        ),
        migrations.RunSQL(
            sql=(
                "CREATE INDEX IF NOT EXISTS pools_posts_seq_sort_idx "
                "ON pools_posts (pool_id, sequence_sort_key, post_id) "
                "WHERE active;"
            ),
            reverse_sql="DROP INDEX IF EXISTS pools_posts_seq_sort_idx;",
        ),
        # 3. Functional indexes for case-insensitive __iexact lookups
        migrations.RunSQL(
            sql=(
                "CREATE INDEX IF NOT EXISTS auth_user_upper_username_idx "
                "ON auth_user (UPPER(username::text));"
            ),
            reverse_sql="DROP INDEX IF EXISTS auth_user_upper_username_idx;",
        ),
        migrations.RunSQL(
            sql=(
                "CREATE INDEX IF NOT EXISTS pools_upper_name_idx "
                "ON pools (UPPER(name::text));"
            ),
            reverse_sql="DROP INDEX IF EXISTS pools_upper_name_idx;",
        ),
        migrations.RunSQL(
            sql=(
                "CREATE INDEX IF NOT EXISTS tag_sub_upper_name_idx "
                "ON tag_subscription (UPPER(name::text));"
            ),
            reverse_sql="DROP INDEX IF EXISTS tag_sub_upper_name_idx;",
        ),
        # 4. Covering index on post_vote (user_id, updated_at DESC) INCLUDE (score, post_id)
        migrations.RunSQL(
            sql=(
                "CREATE INDEX IF NOT EXISTS post_vote_user_upd_inc_idx "
                "ON post_vote (user_id, updated_at DESC) INCLUDE (score, post_id);"
            ),
            reverse_sql="DROP INDEX IF EXISTS post_vote_user_upd_inc_idx;",
        ),
        # 5. Narrow forum_post & wiki_pages FTS triggers to title/body changes only
        migrations.RunSQL(
            sql=(
                "DROP TRIGGER IF EXISTS youjo_forum_post_search_index ON forum_post;\n"
                "CREATE TRIGGER youjo_forum_post_search_index "
                "BEFORE INSERT OR UPDATE OF title, body ON forum_post "
                "FOR EACH ROW EXECUTE FUNCTION youjo_forum_post_search_index_fn();"
            ),
            reverse_sql=(
                "DROP TRIGGER IF EXISTS youjo_forum_post_search_index ON forum_post;\n"
                "CREATE TRIGGER youjo_forum_post_search_index "
                "BEFORE INSERT OR UPDATE ON forum_post "
                "FOR EACH ROW EXECUTE FUNCTION youjo_forum_post_search_index_fn();"
            ),
        ),
        migrations.RunSQL(
            sql=(
                "DROP TRIGGER IF EXISTS youjo_wiki_page_search_index ON wiki_pages;\n"
                "CREATE TRIGGER youjo_wiki_page_search_index "
                "BEFORE INSERT OR UPDATE OF title, body ON wiki_pages "
                "FOR EACH ROW EXECUTE FUNCTION youjo_wiki_page_search_index_fn();"
            ),
            reverse_sql=(
                "DROP TRIGGER IF EXISTS youjo_wiki_page_search_index ON wiki_pages;\n"
                "CREATE TRIGGER youjo_wiki_page_search_index "
                "BEFORE INSERT OR UPDATE ON wiki_pages "
                "FOR EACH ROW EXECUTE FUNCTION youjo_wiki_page_search_index_fn();"
            ),
        ),
    ]
