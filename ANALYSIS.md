# RepostFlow: Code Analysis

Reviewed at commit `fb00f95` on 2026-12-13.

## Status after the 2026-12-13 upgrade

The findings below describe commit `fb00f95`. Since then:

- **Fixed:** C1-C5, H1-H10, M1-M5, M7-M13, M19, L1-L7, L9, L11.
- **Still open:** M6, M14-M18, L8, L10, L12, L13, L15-L17.

---

## Summary

The structure is clean (factory, blueprints, service layer) and the happy path is well covered by tests. The serious problems are in what happens outside the happy path: the wrong file or the wrong metadata can be published, videos can be silently skipped, and the upload queue can stall.

**Checks run** (on a copy of the repo, with no real Google calls):

- Tests: **141 passed, 1 failed**. `test_oauth_start_valid_redirect` fails without a local `client_secrets.json`, so the test depends on your machine.
- 19 bugs were reproduced with a script, plus the `.env.example` crash and the zero poll interval. These are marked **[R]**. Everything else comes from reading the code.
- Not done: the UI was not clicked through in a browser, and nothing was uploaded to YouTube.

---

## 1. Critical: wrong content published, or uploads stop

**C1. A YouTube video can be matched to the wrong local file. [R]**
`app/services/video_detector.py:82`
The matcher tests `norm_stem in norm_title`. Normalising strips everything except `a-z0-9`, so a file named `видео.mp4` becomes `""`, which is "in" every title. `1.mp4` matches "Top 10 goals". The match is marked READY, so an automation rule then uploads the wrong file.
*Fix:* match the video ID or the exact normalised title only; reject empty or very short stems; keep non-Latin letters (`str.isalnum`).

**C2. "Copy Description" and "Copy Tags" switched off are ignored. [R]**
`app/services/upload_service.py:452` and `:457`
`job.upload_description or video.description` falls back to the original when the rule produced an empty value. Text you meant to withhold gets published.
*Fix:* use the job snapshot as it is when the job has an `automation_rule_id`, or test `is not None` and store `""` instead of `None`.

**C3. More than one web worker means duplicate uploads.**
`wsgi.py:30-34`, `deploy/repostflow.service:11`
Every Gunicorn worker (4 configured) starts its own scheduler and folder watcher. The double-upload guard (`_upload_execution_lock`, `_active_job_ids`) lives in one process's memory, so it does not protect across workers.
*Fix:* run the scheduler and watcher in one dedicated process, and claim jobs with an atomic `UPDATE ... WHERE status='pending'`.

**C4. A restart during an upload can stall the whole queue. [R]**
`app/services/scheduler_service.py:265-272`
Nothing resets jobs left in `uploading`. They count against the concurrency limit, so two orphans (the default limit) stop all uploads for good. The UI offers no Retry for them; the only way out is Pause then Resume, or deleting the job.
*Fix:* at startup, set `uploading` and `processing` jobs back to `pending` (after checking whether YouTube already has them).

**C5. A new video can inherit a deleted video's history and never upload. [R]**
`app/services/video_service.py:315`, `config.py:46`
SQLite foreign keys are **off** (the config comment says they are on), so `publishing_history.video_id` still points at the deleted ID. SQLite reuses that ID, and the duplicate check reports the new video as "already published".
*Fix:* enable `PRAGMA foreign_keys=ON`, add `sqlite_autoincrement`, and clean up existing orphan rows.

## 2. High

**H1. A different video with the same title is skipped and marked Completed. [R]**
`upload_service.py:119-135`, `:395-438`
It also copies the other video's YouTube ID onto the job. Recurring titles such as "Daily Vlog" never upload twice.

**H2. Pause does nothing to a running upload. [R]**
`upload_service.py:488-509`
The chunk loop never re-reads the status, then writes `completed` over `paused`. Cancel or Delete removes the row but the transfer to YouTube carries on, and the later commit fails.

**H3. A quota error permanently fails jobs within minutes. [R]**
`upload_service.py:608-616`, `:643`
The message says "paused until tomorrow", but the job goes straight back to `pending`, is retried 30 seconds later, and is `failed` after 3 tries. There is no backoff and no queue-wide pause.

**H4. Unticking "Prevent duplicate uploads" on a rule has no effect. [R]**
`app/routes/automation.py:132`, `:231`
An unticked checkbox is not submitted, and the default is `"1"`.

**H5. Importing a second file with the same name overwrites the first. [R]**
`app/routes/videos.py:478-479` (also `:377-379`)
The old library record then points at the new content, and its jobs would upload it. Invalid files are also left on disk.

**H6. The periodic sweep can ingest half-copied files.**
`app/services/folder_monitor.py:323-329`
`rescan_folder` skips the stability check the live watcher uses. A partly written MKV or faststart MP4 passes FFprobe and can be uploaded truncated. The watcher's 60 s timeout sends long renders down this path. The sweep and watcher can also register one file twice.

**H7. An error after a successful upload causes a second upload.**
`upload_service.py:488-625`
`destination_video_id` is normally committed only after the thumbnail step. A lost response, a "database is locked" commit or a crash leaves the job to be re-run from byte 0. Transient chunk errors are never resumed either (`next_chunk()` has no `num_retries`).

**H8. Copying `.env.example` as the README says gives a crash on startup. [R]**
`.env.example:13`
`sqlite:///instance/repostflow.db` resolves to `instance/instance/…`: "unable to open database file". Your own `.env` uses an absolute path, so you are not affected.

**H9. Reconnecting a channel through another Google account keeps the old account.**
`app/services/channel_service.py:182-191`
`connected_account_id` is not updated, so the channel stays tied to a disconnected account and uploads keep failing.

**H10. Names are injected into JavaScript. [R]**
`automation.html:140`, `settings.html:87`, `channels.html:267`
A rule named `x');alert(1);//` runs script from the delete confirmation. An ordinary apostrophe ("Bob's clips") breaks the handler, so the form submits **without** asking.
*Fix:* `data-*` attributes plus a script listener, or `|tojson`.

## 3. Medium

| # | Issue | Where |
|---|---|---|
| M1 | **[R]** Open redirect: `/auth/login?next=https://evil.example` | `routes/auth.py:33-34` |
| M2 | `OAUTHLIB_INSECURE_TRANSPORT=1` is forced on in production too | `routes/oauth.py:97`, `google_auth.py:171` |
| M3 | OAuth tokens and client secret are stored in plain text if the Fernet key is missing **or invalid** (including the `.env.example` placeholder) | `google_auth.py:53-79` |
| M4 | No `ProxyFix`, so behind Nginx the callback URL and `url_for` are seen as `http` | `app/__init__.py`, `deploy/nginx.conf` |
| M5 | **[R]** "Upload Retry Limit" is saved but never used | `models.py:455` |
| M6 | `app_name`, `default_privacy`, `auto_copy_metadata`, `auto_copy_thumbnail`, `log_level` settings are also unused | `routes/settings.py:84-99` |
| M7 | **[R]** Settings are not validated: interval `0` polls every second and burns quota; `-5` concurrent uploads stops the queue | `routes/settings.py:98-99` |
| M8 | **[R]** Deleting a rule leaves jobs pointing at its ID; a new rule reuses it and takes them over | `automation_service.py:163`, C5 root cause |
| M9 | A deleted video whose file stays in a watched folder is re-added (and re-queued) within 10 minutes | `video_service.py:293` |
| M10 | Loop prevention is direct only: A→B plus B→A rules can repost back and forth | `automation_service.py:79`, `:261` |
| M11 | Tags are capped at 50 items, but YouTube limits total length to 500 characters; `<` `>` in titles are not stripped. Both cause upload errors | `upload_service.py:459` |
| M12 | `retry_job` accepts any status, including `uploading` and `completed` | `upload_service.py:684` |
| M13 | The exception handler does not call `db.session.rollback()`; after a failed commit the handler itself raises and the job stays `uploading` | `upload_service.py:620-625` |
| M14 | Folder picker fallback fills only the folder *name*, which the server resolves against its own working directory | `settings.html:383-386` |
| M15 | Backup zips hold `.env` and the client secret unencrypted; restore does not bring `.env` back (so tokens can be unreadable); the DB path is hard-coded | `backup_service.py:78-191` |
| M16 | Start scripts force-kill whatever process holds port 5000 | `start.bat:25-42`, `deploy/start_windows.py:20` |
| M17 | Production mode sets secure cookies, but `start.bat` serves plain HTTP; with `FLASK_ENV=production`, login breaks on any non-localhost address | `config.py:132` |
| M18 | No login rate limit; the default `SECRET_KEY` is accepted in production | `routes/auth.py`, `config.py:24` |
| M19 | Watched folders marked recursive are not searched recursively when matching YouTube videos | `video_detector.py:74` |

## 4. Low and UI

| # | Issue | Where |
|---|---|---|
| L1 | **[R]** Frame Rate row prints `30.0 fps if video.fps else '—'` | `video_detail.html:140` |
| L2 | **[R]** Live queue: the API never returns completed or failed jobs, so finished rows stay on "Uploading" until reload | `routes/uploads.py:377-382` |
| L3 | Pause button shows only for `uploading` (where it does not work), not for `pending`; no bulk Resume | `upload_queue.html:276` |
| L4 | Error row uses `colspan="9"` on a 10-column table | `upload_queue.html:313` |
| L5 | "Local Folder" badge never appears: compares with `'folder'`, value is `local_folder` | `history.html:118` |
| L6 | "Failed" video count is always 0; nothing sets `VideoStatus.FAILED` | `video_service.py:331` |
| L7 | Notification badge is empty on the Queue and History pages; "Mark all read" has no button | `routes/uploads.py`, `base.html` |
| L8 | "System OK" and "v0.1.0 · Stage 1" are hard-coded | `base.html:98`, `:117` |
| L9 | **[R]** A non-Latin file name cannot be uploaded (`secure_filename` strips the name and extension) | `routes/videos.py:475` |
| L10 | Old thumbnails are never deleted when replaced | `thumbnail_service.py:135` |
| L11 | "Videos Published" counts jobs skipped as duplicates | `routes/dashboard.py:31` |
| L12 | Editing a video's metadata does not update already queued jobs, and the UI does not say so | `automation_service.py:310` |
| L13 | Dashboard and library are not filtered by user (harmless while only one user can register) | `routes/dashboard.py`, `routes/videos.py` |
| L14 | `Any` is used but not imported (hidden by postponed annotations) | `folder_monitor.py:195`, `thumbnail_service.py:120` |
| L15 | `_get_base_ctx` is copied into four route files; `MAX_UPLOAD_RETRIES`, `FOLDER_STABILITY_WAIT`, `PREVENT_DUPLICATE_UPLOADS` are unused | routes, `config.py` |
| L16 | README is out of date (125 tests, "OAuth will be implemented"); `pytest` is not in `requirements.txt` | `README.md`, `requirements.txt` |
| L17 | No schema migration tool; one column is patched by hand | `app/__init__.py:157` |

---

## 5. Function analysis

Verdicts: **OK** means no notable problem found. An ID points to the issue above.

### `app/__init__.py`, `config.py`, `app/models.py`

| Function | What it does | Verdict |
|---|---|---|
| `create_app` | Builds the app, extensions, blueprints, DB | OK; M4 |
| `_ensure_directories` | Creates storage and log folders | OK |
| `_configure_logging` | Console and rotating file logs | OK; skips setup if any handler already exists |
| `_register_blueprints` | Mounts the eight blueprints | OK |
| `_migrate_database_schema` | Adds `prevent_duplicates` column | L17; errors are only a warning |
| `_seed_default_settings` | Inserts default settings | Seeds several unused keys (M6) |
| `_register_security_headers` | CSP and related headers | OK; CSP allows `unsafe-inline`, so it does not stop H10 |
| `get_config` | Picks the config class | OK |
| `ApplicationSetting.get` / `.set` | Read or write a setting | OK; `set` commits each call, no type check (M7) |
| `ConnectedAccount.is_production_token` | Always returns `True` | Placeholder; the UI states this as fact |

### `services/upload_service.py`

| Function | What it does | Verdict |
|---|---|---|
| `is_duplicate_prevention_enabled` | Reads the global switch | OK |
| `check_duplicate_upload` | History, title and job duplicate checks | C5, H1 |
| `ensure_local_thumbnail` | Local thumbnail, or downloads the remote one | OK; downloads any URL stored on the video |
| `upload_video_thumbnail_with_retry` | Sets the thumbnail with backoff | OK; this is the only real backoff in the app |
| `execute_upload_job` | Guards, duplicate checks, upload, history | C2, C3, H2, H3, H7, M11, M13. About 360 lines; split it up |
| `_handle_job_failure` | Counts retries, records final failure | H3 |
| `retry_job` | Resets a job to pending | M12 |
| `pause_job` / `resume_job` | Change status | H2 |
| `cancel_job` | Deletes the job | H2 |
| `run_job_in_background` | Runs a job on a thread | OK; thread is lost on restart (C4) |

### `services/scheduler_service.py` (`SchedulerService`)

| Function | What it does | Verdict |
|---|---|---|
| `init_app`, `stop`, `pause`, `resume`, `is_running`, `is_paused` | Lifecycle | OK; pause does not stop the folder watcher |
| `start` | Registers the three jobs | C3 |
| `get_jobs_info` | Job table for Settings | OK; labels times "UTC" but they are in the scheduler's local zone |
| `run_job_now` | Manual trigger on a thread | OK; can overlap the scheduled run |
| `reschedule_jobs` | Applies a new poll interval | M7 |
| `_get_setting_int` | Integer setting with default | OK |
| `_run_youtube_source_monitor` | Polls source channels | OK |
| `_run_upload_queue_worker` | Starts pending jobs | C3, C4; no backoff (H3) |
| `_run_folder_sweep` | Rescans active folders | H6, M9 |

### `services/automation_service.py`

| Function | What it does | Verdict |
|---|---|---|
| `create_or_update_rule` | Validates and saves a rule | M10; does not check the user owns the channel or folder IDs; can save zero destinations if all are inactive |
| `toggle_rule`, `delete_rule` | Enable or remove | M8 |
| `build_snapshot_metadata` | Final title, description, tags, privacy | OK in itself; its empty values are overridden later (C2) |
| `evaluate_rules_for_video` | Creates upload jobs | M10; awaiting-file jobs stay stuck if the rule is disabled before the file arrives; two rules to one channel: first wins |
| `apply_rule_to_existing_videos` | Runs rules on the library | Runs **all** rules matching the source, not only the chosen one, and even a disabled rule's button queues other rules |

### `services/video_service.py`

| Function | What it does | Verdict |
|---|---|---|
| `parse_tags_to_json` / `parse_tags_to_list` | Tag conversion | OK |
| `add_video_from_local_file` | Validate, thumbnail, register | No unique constraint on path (H6); returns the old record for a reused path (H5) |
| `attach_local_media_to_video` | Links a master file | Does not check current status or whether another video uses the file |
| `update_video_metadata` | Edits metadata | L12; no server-side length limit |
| `set_custom_thumbnail` | Saves a new thumbnail | L10 |
| `delete_video` | Removes record and files | C5, M9; deletes files before the DB commit |
| `get_video_stats` | Status counts | L6 |
| `query_videos` | Search and paging | OK |

### `services/video_detector.py`, `youtube_service.py`

| Function | What it does | Verdict |
|---|---|---|
| `_sanitize_for_matching` | Normalises names | C1 |
| `find_matching_local_file` | Finds a master file | C1, M19 |
| `check_source_channel_for_new_videos` | Detects new uploads | First run imports up to 20 old videos; more than 20 new uploads between polls are missed |
| `check_all_monitored_source_channels` | Checks every source | Appears unused by the app (the scheduler has its own loop) |
| `parse_iso8601_duration` | Duration parsing | OK |
| `get_youtube_client` | Authenticated client | OK |
| `get_uploads_playlist_id` | Uploads playlist ID | OK |
| `fetch_recent_playlist_items` | One page of uploads | OK |
| `fetch_video_details_batch` | Metadata for up to 50 videos | OK; the caller ignores its error |

### `services/channel_service.py`, `google_auth.py`, `notification_service.py`

| Function | What it does | Verdict |
|---|---|---|
| `_build_youtube_service` | Client with error handling | Duplicates `get_youtube_client` |
| `_channel_row_from_api_item` | Maps API data | OK; a subscriber count of `"0"` is handled correctly |
| `fetch_channels_for_account` | Lists own channels | OK |
| `register_channel` | Insert or update | H9; reconnecting also keeps the old role |
| `test_channel_connectivity`, `refresh_channel_metadata` | Check or refresh | OK |
| `disconnect_channel` | Soft delete | OK; no caller asks for revocation |
| `get_user_info_from_credentials` | Google profile | OK |
| `_get_fernet`, `encrypt_credentials`, `decrypt_credentials` | Token encryption | M3 |
| `_build_flow`, `build_authorisation_url` | OAuth start | OK with the pinned library. It uses a new `Flow` on callback, so a library upgrade that turns PKCE on would break login |
| `exchange_code_for_credentials` | Code to token | M2 |
| `credentials_to_dict`, `dict_to_credentials` | Serialisation | OK |
| `get_valid_credentials` | Refreshes tokens | A permanently revoked token is never flagged on the account |
| `revoke_credentials` | Revokes with Google | Sends the access token; sending the refresh token is more reliable |
| `create_notification`, `mark_all_read`, `mark_read` | Notifications | OK; `create_notification` commits the caller's pending changes; `mark_read` appears unused |

### `services/media_service.py`, `thumbnail_service.py`, `folder_monitor.py`, `backup_service.py`

| Function | What it does | Verdict |
|---|---|---|
| `is_ffprobe_available`, `is_ffmpeg_available`, `_parse_fps` | Helpers | OK |
| `inspect_media`, `validate_video_file` | FFprobe checks | OK; do not detect truncated files (H6) |
| `extract_video_frame` | Grabs one frame | OK |
| `optimize_thumbnail` | 1280x720 JPEG | OK; the second save is not re-checked against 2 MB |
| `generate_video_thumbnail`, `process_uploaded_thumbnail` | Create thumbnails | OK; L10 |
| `wait_for_file_stability` | Waits for a copy to finish | Two stable seconds can be too short for renders that pause |
| `VideoFolderEventHandler` methods | Handle new and moved files | OK; H6 race |
| `FolderMonitorManager.start/stop/restart/add_watch/remove_watch` | Watch lifecycle | C3; `add_watch` fails silently if the observer is down |
| `rescan_folder` | Scans existing files | H6, M9 |
| `get_default_backup_dir`, `list_backups` | Backup listing | OK |
| `verify_sqlite_integrity` | Integrity check | OK |
| `create_backup`, `restore_backup` | Backup and restore | M15; restore while the app runs is unsafe |

### Routes

| Route function(s) | Verdict |
|---|---|
| `auth.login` / `logout` / `register` | M1, M18; logout is a GET |
| `oauth.start` / `callback` / `disconnect_account` | M2; otherwise the state check is sound |
| `channels.index`, `update_role`, `toggle_monitoring`, `test_connection`, `refresh_channel`, `check_uploads`, `disconnect` | Ownership checks OK |
| `channels.notifications_mark_read` | Redirects to the referrer; no button calls it (L7) |
| `videos.index` / `detail` | L1, L13; one query pair per destination channel |
| `videos.edit`, `upload_thumbnail`, `generate_thumbnail` | OK; thumbnail-spec code is repeated three times |
| `videos.match_file`, `import_file` | H5, L9 |
| `videos.browse_file_dialog`, `settings.browse_folder_dialog` | Open a dialog on the **server's** desktop; useless for remote access |
| `videos.delete` / `bulk_delete` | C5, M9; bulk errors are swallowed |
| `videos.preview_stream` / `thumbnail_preview` | OK |
| `uploads.index` / `history` | L7; fixed limits of 150 and 200 rows with no paging |
| `uploads.run_job` and single-job actions | H2, M12 |
| `uploads.retry_all_failed`, `bulk_action` | OK; the unused bulk "cancel" marks jobs `failed` |
| `uploads.api_status` / `api_job_detail` | L2 |
| `automation.index`, `create`, `edit`, `rule_data`, `toggle`, `delete`, `apply_existing` | H4, H10 |
| `settings.index`, `update_general`, `toggle_scheduler`, `run_scheduler_job_now` | M6, M7 |
| `settings.add_folder`, `toggle_folder`, `rescan`, `delete_folder` | M14 |
| `dashboard.index` | L11, L13 |

---

## 6. Suggested order of work

1. **Stop wrong publishes:** C1, C2, H5, H6.
2. **Stop duplicates and stalls:** C3, C4, H2, H3, H7.
3. **Fix silent skips:** C5 (with M8), H1.
4. **Small, quick fixes:** H4, H8, H10, M1, L1, L2.
5. **Cleanup:** wire up or remove unused settings, add migrations, add tests for each fix.
