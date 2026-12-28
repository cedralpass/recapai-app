# Review lessons

Bugs that passed the tests and reached production. A reviewer asks each question of every change.
One line each: what went wrong, then the question that would have caught it.

- A template helper used `current_user`, so every digest email crashed in the worker (`82ddc9e`). Does this still work in the RQ worker, where there is no web request?
- A generated migration dropped the vector search index (`70f8f36`). Does the migration change anything the feature didn't ask for?
- A deploy during the send window sent the digest twice (`3234d64`). What happens if the container restarts halfway through this?
- The digest page waited forever, because the tests used plain strings where RQ returns an enum (`28fc142`). Do the mocks return what the real library returns?
