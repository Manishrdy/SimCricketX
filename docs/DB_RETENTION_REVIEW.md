# SimCricketX database retention review

Reviewed scheduled_backup_20261212_030024.db read-only against database/models.py. Age estimates use 2026-12-12 03:00:24 UTC inferred from the filename. Confirm the server clock before applying cutoffs. The identity report expires December 13 and its expiry is not its creation date. No data or application changes were made.

## Where the space goes

SQLite has 56,246 pages of 4 KiB (219.71 MiB), including 95 free pages. Scorecards, matches and partnerships together use 149.65 MiB (68%). Stadium v3 revisions use another 37.22 MiB. Preserve match results, player snapshots, replay records, voided fixtures, stadium revisions and adoption links. Age alone does not establish that they are unused.

The best space opportunity is immutable stadium settings. Across 1,613 revisions, baseline_configs contains 29,950,494 characters but only 15 distinct serialized values totaling 280,585 characters. Store each distinct baseline once and reference it from revisions. Verify exact content equality and historical replay outputs before switching reads. This could avoid about 29.7 million repeated characters. Measure actual page savings on a clone. Do not overwrite past revisions with current defaults.

## Retire once

| Scope | Snapshot | Recommended change |
|---|---:|---|
| login_history | 3,621 rows, 1,112 KiB | Stop writing events in routes/auth_routes.py while preserving the ActiveSession transaction and revocation. Remove /account/login-history, admin history redirect, detail and export history, links and templates. Replace 7/30 day login cohort queries with users.last_login if keeping one latest timestamp. |
| /admin/activity | No dedicated table | Remove route, navigation, tests and the app.py route probe and required route check. This dashboard reads users directly. |
| /admin/auth-events | 35 rows, 28 KiB | Remove listing, resolution and clearing actions, model injection and event writes. All are pending, including 27 email send failures, 5 expired verification tokens and 3 resend limits. Check mail delivery first. Preserve verification, rate limiting and aggregate failure alerts without recipient history. |
| /admin/support-prompt | 360 rows, 76 KiB | Remove analytics and the admin view. Keep the user preference update in /support-prompt/event so opt-outs and cooldowns still work. |
| /admin/identity and descendants | 1 report and 1,088 results, 284 KiB | Retire the report and results together if retiring review. Remove admin handlers across admin_identity_routes and identity_{campaign,email,merge,network,signup}_routes. Keep public handlers separate. First decide how pending or future blocked users can appeal and who will process required approvals. |

The three history tables total 1,216 KiB. Keeping one last-login timestamp is optional (1,282 populated). For zero persistent login timestamps, stop updating it in auth/user_auth.py, clear existing values and remove dependent dashboard, analytics and export fields. Review registration IPs separately (1,508 nonempty), device data, application logs and backup rotation. Removing login history alone leaves those intact.

The identity plan requires a requirements review and go-ahead before implementation. Removing the admin interface does not authorize disabling account safeguards. Preserve 1,509 identity_email_reservations, stable IDs, canonical ownership, unresolved cases, deletion markers and merge records. Check feature flags and open workflows before cutover. Update schema inventories and table references in services/identity_campaign.py, identity_email_change.py and identity_merge.py before dropping tables. Check migrations and startup schema creation too.

## Recurring cleanup

| Data | Proposed policy | Snapshot impact |
|---|---|---|
| failed_login_attempts | Keep /admin/failed-logins for recent failures. Delete only rows older than 48 hours once daily. Keep the configured bot defense window within retention. Avoid blanket clears. Consider dropping email and user agent if the page only needs IP counts. | 62 of 77 eligible, 15 retained. Admin views use 1h and 24h windows. |
| active_sessions | Daily, use last_active and the same SESSION_INACTIVITY_MINUTES as app.py (2,880 here). Recheck expiry in the delete statement. Never use login_at alone. | 289 of 321 eligible, 32 retained. |
| match_diagnostic_events | Daily, keep 7 days unless investigating a specific trace. Parse ISO timestamps with offsets. | All 2,331 eligible, 5.22 MiB allocated. |
| issue_webhook_event | Daily, remove payloads after 7 days for handled or intentionally ignored events. Keep delivery IDs for deduplication for an agreed replay window, initially 90 days. Preserve actual processing errors until resolved. | 218 processed and 307 intentionally ignored. All 307 unprocessed rows are ignored event types. |
| exception_log | Daily, delete 30 days after resolution. Keep open issues and GitHub sync references. | 5 total. |
| Identity data if still enabled | Daily, enforce report expiry and dependent result cleanup. Use service-specific expiry and dependency rules for caches, evidence and attempts. Never expire pending appeals by age alone. | Only report, results and reservations populated in this snapshot. |
| Community | Keep services/community_retention.py rules. Verify worker execution and cascade behavior. | 24h orphan uploads and 30 days for inactive posts, notifications, resolved reports and deleted comments, subject to worker filters. |

Keep user preferences and banner dismissals while their targets exist. Avoid age-based deletion of teams, leagues, auctions, bids, account records, security blocks, counters and community search internals.

## Schema and rollout checks

SQLite integrity_check returned ok. All 77 model tables and their column names match. SQLite also has a sequence table, a virtual search table and four search support tables. This comparison does not certify type, default, nullability or constraint equivalence.

* foreign_key_check returned 32 violations. Missing teams affect 14 match references, 15 fixture references and 2 tournament membership references. One banner dismissal references a missing user. Investigate restoration or mapping before deleting anything related to teams. The orphan dismissal can be removed after confirming the user is gone.
* Separately, 602 non-null matches.motm_player_id values have no matching players.id. The backup lacks that model FK. Verify identifier semantics before adding it. The backup also has a draft_picks auction player FK absent from the model.
* See the inventory for index differences. Check query plans and existing composite coverage before adding indexes. Preserve database-only uniqueness rules. Do not rebuild production from ORM metadata alone.
* The application runs services/data_retention.py daily at 04:00 UTC. A database marker coordinates workers and restarts. Startup catches up a missed cycle. Failures roll back and retry after 15 minutes. Login history keeps its existing 90-day limit while present. Daily cleanup allows up to an extra day of retention. A 48-hour cutoff means records can remain for nearly 72 hours.
* Dry-run against a fresh clone. Test cutoff boundaries, active session refresh, failed-login throttling, account verification, support opt-out, identity workflows, startup and removed routes. Compare FK violations before and after. Deploy compatible readers and writers before removing tables. Verify a restorable backup and apply finite retention to old copies.
* SQLite reuses freed pages. File size may stay unchanged. Measure the freelist after cleanup and consider a one-time maintenance-window VACUUM with sufficient free disk only if file shrinkage matters.

## Model inventory

Allocated KiB include indexes. Differences use column signatures. Index names alone are ignored. Unique constraints and partial predicates require separate review. FK comparisons cover source and target columns.

| Model table | Rows | KiB | Model-only indexes | Database-only indexes | FK differences |
|---|---:|---:|---|---|---|
| match_scorecards | 422982 | 80992 |  |  |   |
| matches | 11279 | 49480 | (away_team_id) (home_team_id) (motm_player_id) (tournament_id) (winner_team_id) |  | model motm_player_id→players.id  |
| stadium_revisions_v3 | 1613 | 38116 |  |  |   |
| match_partnerships | 147968 | 22768 |  |  |   |
| players | 65304 | 11868 |  |  |   |
| match_diagnostic_events | 2331 | 5344 |  |  |   |
| user_players | 8625 | 2720 |  |  |   |
| team_logos | 79 | 2700 |  |  |   |
| tournament_fixtures | 16085 | 2108 |  | (active_match_id) |   |
| login_history | 3621 | 1112 |  |  |   |
| users | 1508 | 1088 | (email_verify_token) (is_admin) (reset_token) | (stable_id) |   |
| team_profiles | 3914 | 1076 |  |  |   |
| master_players | 5577 | 840 |  |  |   |
| teams | 2776 | 540 | (user_id) | (user_id,short_code) |   |
| stadiums | 1178 | 396 |  |  |   |
| user_ground_configs | 88 | 372 |  | (user_id,match_format) |   |
| tournaments | 860 | 300 |  |  |   |
| identity_account_results | 1088 | 276 |  |  |   |
| community_notifications | 1194 | 260 |  |  |   |
| issue_webhook_event | 525 | 220 |  |  |   |
| tournament_teams | 3428 | 204 |  |  |   |
| active_sessions | 321 | 184 |  |  |   |
| user_banner_dismissals | 906 | 176 |  |  |   |
| stadium_adoptions | 833 | 160 |  |  |   |
| fixture_replays | 98 | 144 |  |  |   |
| identity_email_reservations | 1509 | 136 |  |  |   |
| support_prompt_events | 360 | 76 |  |  |   |
| community_posts | 10 | 64 |  |  |   |
| tours | 147 | 44 |  |  |   |
| voided_fixture_matches | 102 | 36 |  |  |   |
| failed_login_attempts | 77 | 32 |  |  |   |
| exception_log | 5 | 32 |  |  |   |
| auth_event_log | 35 | 28 |  |  |   |
| identity_device_sightings | 0 | 24 |  |  |   |
| season_teams | 0 | 24 |  | (access_token) |   |
| auction_bids | 0 | 24 |  |  |   |
| community_comments | 15 | 24 |  |  |   |
| community_images | 3 | 24 |  |  |   |
| auction_audit_logs | 0 | 20 |  |  |   |
| community_reports | 0 | 20 |  |  |   |
| identity_merges | 0 | 20 |  |  |   |
| draft_picks | 0 | 16 | (auction_id) (category_id) |  |  db auction_player_id→auction_players.id |
| auction_chat_messages | 0 | 16 |  |  |   |
| community_votes | 3 | 16 |  |  |   |
| identity_review_cases | 0 | 16 |  |  |   |
| identity_review_evidence | 0 | 16 |  |  |   |
| identity_signup_appeals | 0 | 16 |  |  |   |
| identity_appeal_deliveries | 0 | 16 |  |  |   |
| identity_email_changes | 0 | 16 |  |  |   |
| identity_campaign_members | 0 | 16 |  |  |   |
| leagues | 0 | 12 |  |  |   |
| seasons | 0 | 12 |  |  |   |
| auctions | 0 | 12 |  |  |   |
| auction_categories | 0 | 12 |  |  |   |
| auction_players | 0 | 12 |  |  |   |
| community_mentions | 4 | 12 |  |  |   |
| identity_review_actions | 0 | 12 |  |  |   |
| identity_signup_successes | 0 | 12 |  |  |   |
| identity_signup_attempts | 0 | 12 |  |  |   |
| identity_signup_actions | 0 | 12 |  |  |   |
| identity_network_cache | 0 | 12 |  |  |   |
| identity_network_appeals | 0 | 12 |  |  |   |
| identity_network_actions | 0 | 12 |  |  |   |
| identity_network_events | 0 | 12 |  |  |   |
| identity_archive_owners | 0 | 12 |  |  |   |
| identity_campaign_files | 0 | 12 |  |  |   |
| stadium_revisions_v2 | 16 | 8 |  |  |   |
| blocked_ips | 0 | 8 |  |  |   |
| site_counters | 2 | 8 |  |  |   |
| ip_whitelist | 0 | 8 |  |  |   |
| identity_deletion_markers | 0 | 8 |  |  |   |
| identity_network_budget | 0 | 8 |  |  |   |
| identity_email_campaigns | 0 | 8 |  |  |   |
| identity_campaign_actions | 0 | 8 |  |  |   |
| identity_account_reports | 1 | 8 |  |  |   |
| announcement_banner | 1 | 4 |  |  |   |
| identity_relay_feed | 0 | 4 |  |  |   |

## Operator commands

From the repository root, set DB to the absolute path of the intended SQLite database. Both commands default to read-only previews.

```sh
DB=/absolute/path/to/cricket_sim.db
.venv/bin/python scripts/cleanup_database.py --db "$DB" --dry-run
.venv/bin/python scripts/cleanup_database.py --db "$DB" --apply
```

No cron entry is needed. Manual cleanup bypasses the daily schedule and is optional.

The following migration is one-time only. The current application still requires these tables. First remove readers, writers, and model registrations, deploy compatible code and stop all workers. Allow free space for a full sibling backup. Keep that backup private and expire it according to backup policy.

```sh
.venv/bin/python migration/retire_admin_tracking.py --db "$DB" --dry-run
.venv/bin/python migration/retire_admin_tracking.py --db "$DB" --apply
```
