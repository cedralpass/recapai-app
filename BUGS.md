# Known Bugs

## Consolidate result page crashes when an article has no category

**Status:** Open

`organize_taxonomy_result` calls `cat.category.startswith(...)`, but `User.get_categories()` includes a row with
category `None` while an article is still waiting to be classified. The page then returns a 500, so save an article
and open a Consolidate result straight away to see it. Found while testing forgery protection.

## Split blames the AI when no category is large enough

**Status:** Open

Split only considers categories with 12 or more articles. When there are none, `suggest_splits_task` stores an empty
result without calling the AI, and `suggest_splits_result` shows "AI did not return usable split suggestions. Try
again." Trying again can never help. Seen on 2026-12-30 with an account whose largest category had 7 articles.

**Suggested fix:** tell the two cases apart. When no category is large enough, say "No category has 12 or more
articles yet, so there's nothing to split."

## Consolidate can say it worked when nothing changed

**Status:** Open

The prompt lists each category's themes beside its name (`build_rich_organize_context`), and the AI can return themes
as `old_category` instead of categories. Nothing checks this, so the result page offers merges that match no article,
and `apply_taxonomy` updates nothing but says "Categories have been updated successfully." Seen on 2026-12-30: none of
the 17 suggested mappings matched any of the account's 5 categories.

**Suggested fix:** ignore mappings whose `old_category` isn't one of the user's categories, say so when none are left,
and make the prompt clearer. Checking the prompt needs paid AI calls.

## Web digest job poll never reports "finished"

**Status:** Fixed
**Fixed in:** `recap/jobs.py` (`job_status_value`), used by `routes.digest_job_status` and the API

### Description

`routes.digest_job_status` (`GET /digest/job/<job_id>`) returns `str(job.get_status())`. RQ's
`JobStatus` is a `str` Enum, so on Python 3.12 that is `"JobStatus.FINISHED"`, not `"finished"`,
and the polling JS in `index.html` / `digest.html` (`s.status === 'finished'`) never matches. The
API equivalent (`GET /api/v1/digest/job/<id>`) sends `status.value` and is not affected.

### Fix applied

Both job-status endpoints return `job_status_value(job)` (the enum's `.value`). The web route
tests in `tests/recap/integration/test_digest_routes.py` now mock `get_status` with the real
`JobStatus` enum (they used plain strings, which hid the bug).

## Weekly Digest — Cluster Labeling

**Status:** Fixed  
**Fixed in:** `aiapi/agents/synthesis/nodes.py`

### Description

When clustering by embedding, single-article clusters caused `_label_cluster` to hallucinate
unrelated labels. Confirmed example: "When to Use LangGraph" was labelled "Renewable Energy
Innovations" because only the article title was sent with no category or topic context.

### Fix applied

Two changes in `_cluster_by_embedding` / `_label_cluster`:

1. **Smaller n_clusters**: formula changed from `min(5, len(embedded))` to
   `min(5, max(1, len(embedded) // 2))`, targeting ~2 articles per cluster and preventing
   single-article clusters in most cases.

2. **Category fallback**: `_label_cluster` now returns the article's existing `category` field
   directly when a single-article cluster still occurs, rather than sending a bare title to the AI.

### Regression coverage

`tests/aiapi/unit/test_synthesis_nodes.py` — `TestLabelCluster`, `TestClusterByEmbedding` (8 tests)  
`tests/aiapi/eval/test_clustering_eval.py` — AI eval using the exact title that triggered the bug
