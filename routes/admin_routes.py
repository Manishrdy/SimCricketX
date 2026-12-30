"""Admin route registration."""

import json
import os
import time
from datetime import datetime, timedelta

import yaml
from flask import Response, flash, jsonify, redirect, render_template, request, send_file, session, stream_with_context, url_for
from flask_login import current_user, login_user
from sqlalchemy import func, or_, and_
from services import admin_workspace as workspace
from services.match_archiver import reverse_player_aggregates
from utils.exception_tracker import log_exception
from werkzeug.utils import secure_filename


def register_admin_routes(
    app,
    *,
    login_required,
    admin_required,
    db,
    basedir,
    load_config,
    get_client_ip,
    parse_ip,
    coerce_config_value,
    ADMIN_CONFIG_ALLOWLIST,
    bot_defense_settings,
    _run_scheduled_backup,
    _list_backup_files,
    get_backup_status,
    get_cleanup_status,
    _persist_maintenance_mode,
    get_maintenance_mode,
    psutil,
    log_admin_action,
    update_user_email,
    update_user_password,
    delete_user,
    register_user,
    BLOCKED_IP_MODEL,
    FAILED_LOGIN_MODEL,
    ACTIVE_SESSION_MODEL,
    LOGIN_HISTORY_MODEL,
    IP_WHITELIST_MODEL,
    ANNOUNCEMENT_BANNER_MODEL,
    AUTH_EVENT_MODEL,
    DBUser,
    DBTeam,
    DBTeamProfile,
    DBPlayer,
    DBMatch,
    Tournament,
    MatchScorecard,
    TournamentTeam,
    TournamentFixture,
    MatchPartnership,
    PROJECT_ROOT,
    MATCH_STORE,
    text,
    get_whitelist_mode,
):
    FailedLoginAttempt = FAILED_LOGIN_MODEL
    BlockedIP = BLOCKED_IP_MODEL
    ActiveSession = ACTIVE_SESSION_MODEL
    LoginHistory = LOGIN_HISTORY_MODEL
    IPWhitelistEntry = IP_WHITELIST_MODEL
    AnnouncementBanner = ANNOUNCEMENT_BANNER_MODEL
    AuthEventLog = AUTH_EVENT_MODEL
    BACKUP_DIR = os.path.join(PROJECT_ROOT, "data", "backups")


    def _format_rel_time(dt_val, now):
        if not dt_val:
            return None
        diff = max(0, int((now - dt_val).total_seconds()))
        if diff < 60:
            return "just now"
        if diff < 3600:
            return f"{diff // 60}m ago"
        if diff < 86400:
            return f"{diff // 3600}h ago"
        return f"{diff // 86400}d ago"

    def _build_signups_today_data(today_start):
        now = datetime.utcnow()
        users = (
            db.session.query(DBUser)
            .filter(DBUser.created_at >= today_start)
            .order_by(DBUser.created_at.desc(), DBUser.id.asc())
            .all()
        )
        ids = [u.id for u in users]
        teams_by_user = dict(
            db.session.query(DBTeam.user_id, func.count(DBTeam.id))
            .filter(DBTeam.user_id.in_(ids))
            .group_by(DBTeam.user_id)
            .all()
        ) if ids else {}
        matches_by_user = dict(
            db.session.query(DBMatch.user_id, func.count(DBMatch.id))
            .filter(DBMatch.user_id.in_(ids))
            .group_by(DBMatch.user_id)
            .all()
        ) if ids else {}
        tournaments_by_user = dict(
            db.session.query(Tournament.user_id, func.count(Tournament.id))
            .filter(Tournament.user_id.in_(ids))
            .group_by(Tournament.user_id)
            .all()
        ) if ids else {}
        sessions_by_user = dict(
            db.session.query(ActiveSession.user_id, func.count(ActiveSession.id))
            .filter(ActiveSession.user_id.in_(ids))
            .group_by(ActiveSession.user_id)
            .all()
        ) if ids else {}

        referral_counts = {}
        rows = []
        verified_count = 0
        engaged_count = 0
        for u in users:
            source = (u.referral_source or "").strip() or "Not specified"
            referral_counts[source] = referral_counts.get(source, 0) + 1
            if u.email_verified:
                verified_count += 1
            t_cnt = teams_by_user.get(u.id, 0)
            m_cnt = matches_by_user.get(u.id, 0)
            tr_cnt = tournaments_by_user.get(u.id, 0)
            s_cnt = sessions_by_user.get(u.id, 0)
            if t_cnt > 0 or m_cnt > 0 or tr_cnt > 0 or u.community_engaged_at:
                engaged_count += 1
            rows.append({
                "email": u.id,
                "display_name": u.display_name or "",
                "referral_source": u.referral_source or None,
                "referral_label": source,
                "email_verified": bool(u.email_verified),
                "is_admin": bool(u.is_admin),
                "is_banned": bool(u.is_banned),
                "is_locked": bool(u.lockout_until and u.lockout_until > now),
                "ip_address": u.ip_address or "Unknown",
                "created_at_iso": u.created_at.isoformat() if u.created_at else None,
                "created_at_utc": u.created_at.strftime("%H:%M:%S UTC") if u.created_at else "Unknown",
                "created_at_rel": _format_rel_time(u.created_at, now) or "Unknown",
                "last_login_iso": u.last_login.isoformat() if u.last_login else None,
                "last_login_utc": u.last_login.strftime("%H:%M:%S UTC") if u.last_login else None,
                "last_login_rel": _format_rel_time(u.last_login, now),
                "teams_count": t_cnt,
                "matches_count": m_cnt,
                "tournaments_count": tr_cnt,
                "active_sessions": s_cnt,
                "community_engaged": bool(u.community_engaged_at),
                "detail_url": url_for("admin_user_detail", user_email=u.id),
            })

        breakdown = [
            {"source": src, "count": cnt}
            for src, cnt in sorted(referral_counts.items(), key=lambda kv: (-kv[1], kv[0]))
        ]
        return {
            "date_utc": today_start.strftime("%b %d, %Y"),
            "total": len(rows),
            "verified_count": verified_count,
            "unverified_count": len(rows) - verified_count,
            "engaged_count": engaged_count,
            "referral_breakdown": breakdown,
            "users": rows,
        }

    @app.route('/admin/match-activity')
    @login_required
    @admin_required
    def admin_match_activity():
        from services.admin_match_activity import match_activity
        data = match_activity()
        response = (jsonify(data) if request.args.get('format') == 'json'
                    else app.make_response(render_template('admin/match_activity.html', data=data)))
        response.headers['Cache-Control'] = 'no-store'
        return response

    @app.route('/admin/dashboard')
    @login_required
    @admin_required
    def admin_dashboard():
        """Admin dashboard home"""
        try:
            today_start = datetime.utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
            if request.args.get('format') == 'signups_today':
                return jsonify(_build_signups_today_data(today_start))

            stats = {}
            stats['total_users'] = db.session.query(DBUser).count()
            stats['total_teams'] = db.session.query(DBTeam).count()
            stats['total_matches'] = db.session.query(DBMatch).count()
            stats['total_tournaments'] = db.session.query(Tournament).count()

            # Database size
            db_path = os.path.join(basedir, 'cricket_sim.db')
            if os.path.exists(db_path):
                stats['db_size_mb'] = round(os.path.getsize(db_path) / (1024 * 1024), 2)
            else:
                stats['db_size_mb'] = 0

            # Active users (logged in last 7 days)
            seven_days_ago = datetime.utcnow() - timedelta(days=7)
            stats['active_users_7d'] = db.session.query(DBUser).filter(DBUser.last_login >= seven_days_ago).count()

            # Active match instances
            stats['active_matches'] = MATCH_STORE.metrics()['total']
            stats['live_matches'] = stats['active_matches']

            # Active sessions count
            stats['active_sessions'] = ActiveSession.query.count()

            # Today's counters
            cutoff_1h   = datetime.utcnow() - timedelta(hours=1)
            signups_today_data        = _build_signups_today_data(today_start)
            stats['signups_today']    = signups_today_data['total']
            stats['matches_today']    = DBMatch.query.filter(DBMatch.date >= today_start).count()
            stats['failed_logins_1h'] = FailedLoginAttempt.query.filter(
                FailedLoginAttempt.timestamp >= cutoff_1h
            ).count()

            # Recent user logins
            recent_users = db.session.query(DBUser).order_by(DBUser.last_login.desc()).limit(10).all()
            recent_activity = []
            for user in recent_users:
                if user.last_login:
                    time_diff = datetime.utcnow() - user.last_login
                    if time_diff.days > 0:
                        time_str = f"{time_diff.days}d ago"
                    elif time_diff.seconds > 3600:
                        time_str = f"{time_diff.seconds // 3600}h ago"
                    else:
                        time_str = f"{max(1, time_diff.seconds // 60)}m ago"
                    recent_activity.append({
                        'email': user.id,
                        'action': 'logged in',
                        'time': time_str
                    })

            return render_template('admin/dashboard.html',
                                   stats=stats,
                                   recent_activity=recent_activity,
                                   signups_today_data=signups_today_data)
        except Exception as e:
            log_exception(e)
            app.logger.error(f"[Admin] Dashboard error: {e}", exc_info=True)
            return "Error loading dashboard", 500

    @app.route('/admin/users')
    @login_required
    @admin_required
    def admin_users():
        """Bounded user directory; related counts are fetched once per batch."""
        selected = request.args.get('filter', 'recent')
        if selected not in {'recent', 'all', 'admin', 'user', 'banned', 'unverified'}:
            selected = 'recent'
        query = DBUser.query
        search = request.args.get('q', '').strip()[:120]
        if search:
            query = query.filter(or_(DBUser.id.contains(search, autoescape=True),
                                     DBUser.display_name.contains(search, autoescape=True)))
        filters = {'admin': DBUser.is_admin.is_(True), 'user': DBUser.is_admin.is_(False),
                   'banned': DBUser.is_banned.is_(True), 'unverified': DBUser.email_verified.is_(False)}
        if selected in filters:
            query = query.filter(filters[selected])
        cursor = request.args.get('cursor') if selected != 'recent' else None
        if cursor:
            try:
                stamp, email = json.loads(cursor)
                if not isinstance(email, str) or (stamp is not None and not isinstance(stamp, str)):
                    raise ValueError('Invalid cursor')
                if stamp is None:
                    query = query.filter(DBUser.created_at.is_(None), DBUser.id > email)
                else:
                    date = datetime.fromisoformat(stamp)
                    query = query.filter(or_(DBUser.created_at < date, DBUser.created_at.is_(None),
                                             and_(DBUser.created_at == date, DBUser.id > email)))
            except (ValueError, TypeError):
                return jsonify(error='Invalid pagination cursor'), 400
        batch = query.order_by(DBUser.created_at.desc(), DBUser.id.asc()).limit(30 if selected == 'recent' else 31).all()
        users = batch[:30]
        ids = [u.id for u in users]
        teams = dict(db.session.query(DBTeam.user_id, func.count(DBTeam.id)).filter(
            DBTeam.user_id.in_(ids)).group_by(DBTeam.user_id).all()) if ids else {}
        matches = dict(db.session.query(DBMatch.user_id, func.count(DBMatch.id)).filter(
            DBMatch.user_id.in_(ids)).group_by(DBMatch.user_id).all()) if ids else {}
        now = datetime.utcnow()
        user_data = [dict(email=u.id, display_name=u.display_name, is_admin=u.is_admin,
                          is_banned=u.is_banned, email_verified=u.email_verified,
                          is_locked=bool(u.lockout_until and u.lockout_until > now),
                          created_at=u.created_at, last_login=u.last_login,
                          teams_count=teams.get(u.id, 0), matches_count=matches.get(u.id, 0)) for u in users]
        next_url = None
        if selected != 'recent' and len(batch) > 30:
            last = users[-1]
            next_url = url_for('admin_users', filter=selected, q=search,
                               cursor=json.dumps([last.created_at.isoformat() if last.created_at else None, last.id]))
        if request.args.get('partial') == '1':
            return jsonify(html=render_template('admin/_user_rows.html', users=user_data), next_url=next_url)
        return render_template('admin/users_list.html', users=user_data, selected=selected,
                               search=search, next_url=next_url)

    @app.route('/admin/users/<user_email>')
    @login_required
    @admin_required
    def admin_user_detail(user_email):
        user = db.session.get(DBUser, user_email)
        if not user:
            return render_template('404.html'), 404
        tab = request.args.get('tab', 'overview')
        if tab not in {'overview', 'security', 'actions'}:
            tab = 'overview'
        loaders = {'overview': lambda: workspace.user_overview(user_email),
                   'security': lambda: workspace.user_security(user_email, request.args),
                   'actions': lambda: {}}
        data = loaders[tab]()
        now = datetime.utcnow()
        def page_url(key, page):
            args = {}
            args.update(tab='security', **{key: page})
            return url_for('admin_user_detail', user_email=user_email, **args)
        return render_template('admin/user_workspace.html', user=user, tab=tab, data=data,
                               now=now, locked=bool(user.lockout_until and user.lockout_until > now),
                               page_url=page_url)

    @app.route('/admin/users/<user_email>/360')
    @login_required
    @admin_required
    def admin_user_360(user_email):
        if not db.session.get(DBUser, user_email):
            return render_template('404.html'), 404
        return redirect(url_for('admin_user_detail', user_email=user_email, tab='overview'))

    @app.route('/admin/users/<user_email>/change-email', methods=['POST'])
    @login_required
    @admin_required
    def admin_change_email(user_email):
        """Change user email"""
        try:
            new_email = request.form.get('new_email', '').strip()
            if not new_email:
                return jsonify({"error": "New email is required"}), 400
            target = db.session.get(DBUser, user_email)
            if target and target.is_admin:
                return jsonify({"error": "Cannot modify admin account email from this panel"}), 400

            success, message = update_user_email(user_email, new_email, current_user.id)
            if success:
                return jsonify({"message": message}), 200
            else:
                return jsonify({"error": message}), 400
        except Exception as e:
            log_exception(e)
            app.logger.error(f"[Admin] Change email error: {e}", exc_info=True)
            return jsonify({"error": "Failed to change email"}), 500

    @app.route('/admin/users/<user_email>/reset-password', methods=['POST'])
    @login_required
    @admin_required
    def admin_reset_password(user_email):
        """Reset user password"""
        try:
            new_password = request.form.get('new_password', '')
            if not new_password:
                return jsonify({"error": "New password is required"}), 400
            target = db.session.get(DBUser, user_email)
            if target and target.is_admin:
                return jsonify({"error": "Cannot reset admin account password from this panel"}), 400

            success, message = update_user_password(user_email, new_password, current_user.id)
            if success:
                return jsonify({"message": message}), 200
            else:
                return jsonify({"error": message}), 400
        except Exception as e:
            log_exception(e)
            app.logger.error(f"[Admin] Reset password error: {e}", exc_info=True)
            return jsonify({"error": "Failed to reset password"}), 500

    @app.route('/admin/users/unverified')
    @login_required
    @admin_required
    def admin_unverified_users():
        """Cleanup console with an at-a-glance backlog overview (same eligibility as the API)."""
        now = datetime.utcnow()
        base = DBUser.query.filter(DBUser.email_verified.is_(False), DBUser.is_admin.is_(False),
                                   DBUser.id != current_user.id)
        month_ago = now - timedelta(days=30)
        recent = [created for created, in base.filter(DBUser.created_at.between(month_ago, now))
                  .with_entities(DBUser.created_at)]
        daily = [0] * 30  # index 0 = registered within the last 24 hours
        for created in recent:
            daily[min(29, max(0, (now - created).days))] += 1
        oldest = base.with_entities(func.min(DBUser.created_at)).scalar()
        oldest_days = max(0, (now - oldest).days) if oldest else None
        stats = {
            'total': base.count(),
            'day': daily[0],
            'week': sum(daily[:7]),
            'month': len(recent),
            'stale': base.filter(DBUser.created_at <= month_ago).count(),
            'oldest_days': oldest_days,
            'all_window_days': max(365, (oldest_days or 0) + 1),
            'daily': daily,
            'peak': max(daily) or 1,
        }
        return render_template('admin/unverified_users.html', stats=stats)

    @app.route('/admin/api/users/unverified/delete', methods=['POST'])
    @login_required
    @admin_required
    def admin_delete_unverified_users():
        """Use a rolling UTC window or the original minimum-age API filter."""
        data = request.get_json(silent=True)
        if (not isinstance(data, dict)
                or set(data) - {'last_days', 'min_days', 'emails', 'confirm'}
                or ('last_days' in data) == ('min_days' in data)):
            return jsonify(error="Specify either last_days or min_days, optional emails and confirm"), 400
        window = 'last_days' in data
        days = data['last_days' if window else 'min_days']
        confirm = data.get('confirm', False)
        if type(days) is not int or days < 1 or type(confirm) is not bool:
            return jsonify(error="Use a positive integer day count and boolean confirm"), 400
        now = datetime.utcnow()
        try:
            cutoff = now - timedelta(days=days)
        except OverflowError:
            return jsonify(error="Day count out of range"), 400

        actor = current_user.id
        eligible = DBUser.query.filter(
            DBUser.email_verified.is_(False), DBUser.is_admin.is_(False),
            DBUser.id != actor,
            DBUser.created_at.between(cutoff, now) if window else DBUser.created_at <= cutoff,
        )
        if 'emails' in data:
            emails = data['emails']
            if not isinstance(emails, list) or not emails or not all(
                isinstance(e, str) and e.strip() for e in emails
            ):
                return jsonify(error="emails must be a nonempty list of addresses"), 400
            eligible = eligible.filter(DBUser.id.in_({e.strip().lower() for e in emails}))

        if not confirm:
            rows = eligible.with_entities(DBUser.id, DBUser.created_at).order_by(
                DBUser.created_at.asc(), DBUser.id.asc()
            )
            users = [
                {"email": email, "created_at": created.isoformat() + "Z",
                 "days_since_registration": (now - created).days}
                for email, created in rows
            ]
            return jsonify(preview=True, users=users, count=len(users),
                           matched=[user["email"] for user in users])

        matches = [email for email, in eligible.with_entities(DBUser.id).order_by(DBUser.id)]

        deleted, skipped, failed = [], [], []
        for email in matches:
            # delete_user commits each account. Recheck under a write lock
            # (SQLite ignores FOR UPDATE) so concurrent verification wins if first.
            if email != email.lower().strip():
                skipped.append(email)
                continue
            try:
                locked = eligible.filter(DBUser.id == email).update(
                    {DBUser.email_verified: False}, synchronize_session=False
                )
                if not locked:
                    skipped.append(email)
                elif delete_user(email, actor):
                    deleted.append(email)
                    continue
                else:
                    failed.append(email)
            except Exception as exc:
                log_exception(exc)
                failed.append(email)
            db.session.rollback()
        return jsonify(preview=False, deleted=deleted, count=len(deleted),
                       skipped=skipped, failed=failed), 207 if failed else 200

    @app.route('/admin/users/<user_email>/delete', methods=['POST'])
    @login_required
    @admin_required
    def admin_delete_user(user_email):
        """Delete user (cannot delete admin or self)"""
        try:
            if user_email == current_user.id:
                return jsonify({"error": "Cannot delete your own account"}), 400

            target = db.session.get(DBUser, user_email)
            if target and target.is_admin:
                return jsonify({"error": "Cannot delete an admin account"}), 400

            success = delete_user(user_email, current_user.id)
            if success:
                return jsonify({"message": f"User {user_email} deleted successfully"}), 200
            else:
                return jsonify({"error": "Failed to delete user"}), 400
        except Exception as e:
            log_exception(e)
            app.logger.error(f"[Admin] Delete user error: {e}", exc_info=True)
            return jsonify({"error": "Failed to delete user"}), 500

    @app.route('/admin/database/stats')
    @login_required
    @admin_required
    def admin_database_stats():
        return redirect(url_for('admin_health', tab='database'))

    @app.route('/admin/database/optimize', methods=['POST'])
    @login_required
    @admin_required
    def admin_optimize_database():
        """Optimize database (VACUUM)"""
        try:
            db.session.execute(text('VACUUM'))
            db.session.commit()
            app.logger.info(f"[Admin] Database optimized by {current_user.id}")
            log_admin_action(current_user.id, 'optimize_db', None, 'Database VACUUM executed', request.remote_addr)
            return jsonify({"message": "Database optimized successfully"}), 200
        except Exception as e:
            log_exception(e)
            app.logger.error(f"[Admin] Database optimize error: {e}", exc_info=True)
            return jsonify({"error": "Failed to optimize database"}), 500

    # --- User Activity Dashboard ---
    @app.route('/admin/activity')
    @login_required
    @admin_required
    def admin_activity():
        """User activity dashboard with signup/login trends"""
        try:
            from sqlalchemy import func as sa_func

            # Signups per day (last 30 days)
            thirty_days_ago = datetime.utcnow() - timedelta(days=30)
            signups_raw = db.session.query(
                sa_func.date(DBUser.created_at).label('day'),
                sa_func.count(DBUser.id).label('count')
            ).filter(DBUser.created_at >= thirty_days_ago).group_by(sa_func.date(DBUser.created_at)).all()

            signups_data = {str(row.day): row.count for row in signups_raw}

            # Logins per day (last 30 days)
            logins_raw = db.session.query(
                sa_func.date(DBUser.last_login).label('day'),
                sa_func.count(DBUser.id).label('count')
            ).filter(DBUser.last_login >= thirty_days_ago).group_by(sa_func.date(DBUser.last_login)).all()

            logins_data = {str(row.day): row.count for row in logins_raw}

            # Matches per day (last 30 days)
            matches_raw = db.session.query(
                sa_func.date(DBMatch.date).label('day'),
                sa_func.count(DBMatch.id).label('count')
            ).filter(DBMatch.date >= thirty_days_ago).group_by(sa_func.date(DBMatch.date)).all()

            matches_data = {str(row.day): row.count for row in matches_raw}

            # Build 30-day date list
            days = []
            for i in range(30, -1, -1):
                d = (datetime.utcnow() - timedelta(days=i)).strftime('%Y-%m-%d')
                days.append(d)

            chart_data = {
                'labels': days,
                'signups': [signups_data.get(d, 0) for d in days],
                'logins': [logins_data.get(d, 0) for d in days],
                'matches': [matches_data.get(d, 0) for d in days],
            }

            # Top users by matches
            top_users = db.session.query(
                DBUser.id,
                sa_func.count(DBMatch.id).label('match_count')
            ).outerjoin(DBMatch, DBUser.id == DBMatch.user_id).group_by(DBUser.id).order_by(sa_func.count(DBMatch.id).desc()).limit(10).all()

            return render_template('admin/activity.html',
                                   chart_data=json.dumps(chart_data),
                                   top_users=top_users)
        except Exception as e:
            log_exception(e)
            app.logger.error(f"[Admin] Activity page error: {e}", exc_info=True)
            return "Error loading activity", 500

    # --- System Health Page ---
    @app.route('/admin/health')
    @login_required
    @admin_required
    def admin_health():
        tab = request.args.get('tab', 'overview')
        if tab not in {'overview', 'database', 'tasks'}:
            tab = 'overview'
        loaders = {
            'overview': lambda: workspace.system_overview(PROJECT_ROOT, psutil, MATCH_STORE),
            'database': workspace.database_metrics,
            'tasks': lambda: workspace.system_tasks(PROJECT_ROOT, get_backup_status, get_cleanup_status),
        }
        return render_template('admin/system_workspace.html', tab=tab, data=loaders[tab](), updated_at=datetime.utcnow())

    # --- Backup Management ---
    @app.route('/admin/backups')
    @login_required
    @admin_required
    def admin_backups():
        """List and manage database backups"""
        try:
            backups = _list_backup_files(prefix_filter=None)
            return render_template('admin/backups.html', backups=backups)
        except Exception as e:
            log_exception(e)
            app.logger.error(f"[Admin] Backups page error: {e}", exc_info=True)
            return "Error loading backups", 500


    @app.route('/admin/backups/create', methods=['POST'])
    @login_required
    @admin_required
    def admin_create_backup():
        """Manually trigger a backup"""
        try:
            _run_scheduled_backup()
            log_admin_action(current_user.id, 'create_backup', None, 'Manual backup created', request.remote_addr)
            return jsonify({"message": "Backup created successfully"}), 200
        except Exception as e:
            log_exception(e)
            app.logger.error(f"[Admin] Manual backup error: {e}", exc_info=True)
            return jsonify({"error": "Failed to create backup"}), 500

    @app.route('/admin/backups/<filename>/download')
    @login_required
    @admin_required
    def admin_download_backup(filename):
        """Download a specific backup file"""
        try:
            safe_name = secure_filename(filename)
            path = os.path.join(BACKUP_DIR, safe_name)
            if not os.path.exists(path):
                return jsonify({"error": "Backup not found"}), 404
            log_admin_action(current_user.id, 'download_backup', safe_name, 'Backup file downloaded', request.remote_addr)
            return send_file(path, as_attachment=True, download_name=safe_name, mimetype='application/x-sqlite3')
        except Exception as e:
            log_exception(e)
            return jsonify({"error": "Download failed"}), 500

    @app.route('/admin/backups/<filename>/delete', methods=['POST'])
    @login_required
    @admin_required
    def admin_delete_backup(filename):
        """Delete a specific backup file"""
        try:
            safe_name = secure_filename(filename)
            path = os.path.join(BACKUP_DIR, safe_name)
            if not os.path.exists(path):
                return jsonify({"error": "Backup not found"}), 404
            os.remove(path)
            log_admin_action(current_user.id, 'delete_backup', safe_name, 'Backup file deleted', request.remote_addr)
            return jsonify({"message": f"Backup {safe_name} deleted"}), 200
        except Exception as e:
            log_exception(e)
            return jsonify({"error": "Failed to delete backup"}), 500

    # --- User Impersonation ---
    @app.route('/admin/impersonate/<user_email>', methods=['POST'])
    @login_required
    @admin_required
    def admin_impersonate(user_email):
        """Impersonate a user (login as them). Stores original admin session."""
        try:
            target = db.session.get(DBUser, user_email)
            if not target:
                return jsonify({"error": "User not found"}), 404

            if target.is_admin:
                return jsonify({"error": "Cannot impersonate another admin"}), 400

            # Store admin identity/session for returning later.
            session['impersonating_from'] = current_user.id
            session['impersonating_from_token'] = session.get('session_token')
            log_admin_action(current_user.id, 'impersonate', user_email, f'Started impersonating {user_email}', get_client_ip())

            login_user(target)
            try:
                import secrets
                # Mirror the single-active-session invariant enforced at normal
                # login: without this, the impersonated user would see a second,
                # unexplained "session" on their own Active Sessions page.
                ActiveSession.query.filter_by(user_id=user_email).delete(synchronize_session=False)
                token = secrets.token_hex(32)
                session['session_token'] = token
                active = ActiveSession(
                    session_token=token,
                    user_id=user_email,
                    ip_address=get_client_ip(),
                    user_agent=request.user_agent.string[:300] if request.user_agent.string else None
                )
                db.session.add(active)
                db.session.commit()
            except Exception:
                log_exception(source="sqlite")
                db.session.rollback()
            flash(f"Now viewing as {user_email}. Click 'Stop Impersonating' to return.", "info")
            return redirect(url_for('home'))
        except Exception as e:
            log_exception(e)
            app.logger.error(f"[Admin] Impersonate error: {e}", exc_info=True)
            return jsonify({"error": "Failed to impersonate"}), 500

    @app.route('/admin/stop-impersonation')
    @login_required
    def admin_stop_impersonation():
        """Return to the original admin account after impersonation."""
        try:
            current_token = session.get('session_token')
            original_admin = session.pop('impersonating_from', None)
            original_admin_token = session.pop('impersonating_from_token', None)
            if not original_admin:
                return redirect(url_for('home'))

            # End the impersonated user's active session token.
            if current_token:
                ActiveSession.query.filter_by(session_token=current_token).delete()
                db.session.commit()

            admin_user = db.session.get(DBUser, original_admin)
            if admin_user and admin_user.is_admin:
                log_admin_action(original_admin, 'stop_impersonate', current_user.id, 'Stopped impersonation')
                login_user(admin_user)
                if original_admin_token:
                    existing = ActiveSession.query.filter_by(
                        session_token=original_admin_token,
                        user_id=original_admin
                    ).first()
                    if existing:
                        existing.last_active = datetime.utcnow()
                        session['session_token'] = original_admin_token
                        db.session.commit()
                    else:
                        import secrets
                        token = secrets.token_hex(32)
                        session['session_token'] = token
                        db.session.add(ActiveSession(
                            session_token=token,
                            user_id=original_admin,
                            ip_address=get_client_ip(),
                            user_agent=request.user_agent.string[:300] if request.user_agent.string else None
                        ))
                        db.session.commit()
                flash("Returned to admin account.", "info")
                return redirect(url_for('admin_dashboard'))
            else:
                return redirect(url_for('home'))
        except Exception as e:
            log_exception(e)
            app.logger.error(f"[Admin] Stop impersonate error: {e}", exc_info=True)
            return redirect(url_for('home'))

    # --- Config Management ---
    @app.route('/admin/config')
    @login_required
    @admin_required
    def admin_config():
        """View and edit configuration"""
        try:
            config_path = os.getenv("SIMCRICKETX_CONFIG_PATH") or os.path.join(basedir, "config", "config.yaml")
            with open(config_path, "r") as f:
                current_config = yaml.safe_load(f) or {}

            # Mask sensitive values for display
            display_config = {}
            for section, values in current_config.items():
                if isinstance(values, dict):
                    display_config[section] = {}
                    for key, val in values.items():
                        if any(s in key.lower() for s in ['token', 'secret', 'password', 'key']):
                            display_config[section][key] = '***HIDDEN***'
                        else:
                            display_config[section][key] = val
                else:
                    display_config[section] = values

            return render_template('admin/config.html', display_config=display_config)
        except Exception as e:
            log_exception(e)
            app.logger.error(f"[Admin] Config page error: {e}", exc_info=True)
            return "Error loading config", 500

    @app.route('/admin/config/update', methods=['POST'])
    @login_required
    @admin_required
    def admin_config_update():
        """Update a config value"""
        try:
            section = request.form.get('section', '').strip()
            key = request.form.get('key', '').strip()
            value = request.form.get('value', '').strip()

            # Backward-compatible form: key can be passed as "section.key".
            if not section and '.' in key:
                section, key = key.split('.', 1)
                section = section.strip()
                key = key.strip()

            if not section or not key:
                return jsonify({"error": "Section and key are required"}), 400
            if any(s in key.lower() for s in ['token', 'secret', 'password', 'key']):
                return jsonify({"error": "Sensitive keys cannot be updated from the admin UI"}), 403
            section_schema = ADMIN_CONFIG_ALLOWLIST.get(section, {})
            expected_type = section_schema.get(key)
            if expected_type is None:
                return jsonify({"error": f"Config field {section}.{key} is not editable from admin UI"}), 400

            config_path = os.getenv("SIMCRICKETX_CONFIG_PATH") or os.path.join(basedir, "config", "config.yaml")
            with open(config_path, "r") as f:
                current_config = yaml.safe_load(f) or {}

            if section not in current_config:
                current_config[section] = {}

            old_value = current_config.get(section, {}).get(key, '')
            value = coerce_config_value(value, expected_type)
            if section == "rate_limits":
                if key in {"max_requests", "window_seconds", "admin_multiplier"} and value <= 0:
                    return jsonify({"error": f"{section}.{key} must be greater than zero"}), 400
            current_config[section][key] = value

            with open(config_path, "w") as f:
                yaml.safe_dump(current_config, f, default_flow_style=False, sort_keys=False)

            old_safe = "***HIDDEN***" if any(s in key.lower() for s in ['token', 'secret', 'password', 'key']) else str(old_value)
            new_safe = "***HIDDEN***" if any(s in key.lower() for s in ['token', 'secret', 'password', 'key']) else str(value)
            log_admin_action(current_user.id, 'update_config', f"{section}.{key}", f"Changed from '{old_safe}' to '{new_safe}'", get_client_ip())
            return jsonify({"message": f"Config {section}.{key} updated"}), 200
        except ValueError as ve:
            log_exception(ve)
            return jsonify({"error": str(ve)}), 400
        except Exception as e:
            log_exception(e)
            app.logger.error(f"[Admin] Config update error: {e}", exc_info=True)
            return jsonify({"error": "Failed to update config"}), 500


    # --- Maintenance Mode Toggle ---
    @app.route('/admin/maintenance/toggle', methods=['POST'])
    @login_required
    @admin_required
    def admin_toggle_maintenance():
        """Toggle maintenance mode on/off (admin only)."""
        next_state = not bool(get_maintenance_mode())
        _persist_maintenance_mode(next_state)
        state = 'enabled' if next_state else 'disabled'
        log_admin_action(current_user.id, 'toggle_maintenance', state, f'Maintenance mode {state}', request.remote_addr)
        app.logger.info(f"[Admin] Maintenance mode {state} by {current_user.id}")
        return jsonify({"maintenance_mode": bool(get_maintenance_mode()), "message": f"Maintenance mode {state}"}), 200

    @app.route('/admin/maintenance/status')
    @login_required
    @admin_required
    def admin_maintenance_status():
        """Get current maintenance mode status."""
        return jsonify({"maintenance_mode": bool(get_maintenance_mode())}), 200

    # --- Ban / Suspend Users ---
    @app.route('/admin/users/<user_email>/ban', methods=['POST'])
    @login_required
    @admin_required
    def admin_ban_user(user_email):
        user = db.session.get(DBUser, user_email)
        if not user:
            return jsonify({"error": "User not found"}), 404
        if user.is_admin:
            return jsonify({"error": "Cannot ban an admin"}), 400
        reason = request.form.get('reason', '').strip() or 'No reason provided'
        duration = request.form.get('duration', '').strip()  # e.g. '7' for 7 days, empty=permanent
        user.is_banned = True
        user.ban_reason = reason
        if duration and duration.isdigit() and int(duration) > 0:
            user.banned_until = datetime.utcnow() + timedelta(days=int(duration))
        else:
            user.banned_until = None  # permanent
        db.session.commit()
        # Terminate their active sessions
        ActiveSession.query.filter_by(user_id=user_email).delete()
        db.session.commit()
        until_str = f"for {duration} days" if duration and duration.isdigit() else "permanently"
        log_admin_action(current_user.id, 'ban_user', user_email, f"Banned {until_str}: {reason}", request.remote_addr)
        return jsonify({"message": f"User {user_email} banned {until_str}"}), 200

    @app.route('/admin/users/<user_email>/unban', methods=['POST'])
    @login_required
    @admin_required
    def admin_unban_user(user_email):
        user = db.session.get(DBUser, user_email)
        if not user:
            return jsonify({"error": "User not found"}), 404
        user.is_banned = False
        user.banned_until = None
        user.ban_reason = None
        db.session.commit()
        log_admin_action(current_user.id, 'unban_user', user_email, 'Ban lifted', request.remote_addr)
        return jsonify({"message": f"User {user_email} unbanned"}), 200

    # --- Account Lockout Unlock ---
    @app.route('/admin/users/<user_email>/unlock', methods=['POST'])
    @login_required
    @admin_required
    def admin_unlock_user(user_email):
        """Clear account lockout for a user."""
        user = db.session.get(DBUser, user_email)
        if not user:
            return jsonify({"error": "User not found"}), 404
        user.lockout_until = None
        user.lockout_count = 0
        user.lockout_window_start = None
        try:
            db.session.commit()
        except Exception as e:
            log_exception(e)
            db.session.rollback()
            app.logger.error(f"[Admin] Unlock user error for {user_email}: {e}")
            return jsonify({"error": "Failed to unlock account"}), 500
        log_admin_action(current_user.id, 'unlock_user', user_email, 'Account lockout cleared', request.remote_addr)
        return jsonify({"message": f"Account lockout cleared for {user_email}"}), 200

    # --- Force Password Reset ---
    @app.route('/admin/users/<user_email>/force-reset', methods=['POST'])
    @login_required
    @admin_required
    def admin_force_password_reset(user_email):
        user = db.session.get(DBUser, user_email)
        if not user:
            return jsonify({"error": "User not found"}), 404
        if user.is_admin:
            return jsonify({"error": "Cannot force reset on admin"}), 400
        user.force_password_reset = True
        db.session.commit()
        log_admin_action(current_user.id, 'force_password_reset', user_email, 'Flagged for password reset', request.remote_addr)
        return jsonify({"message": f"{user_email} will be forced to change password on next login"}), 200

    # --- Active Sessions ---
    @app.route('/admin/sessions')
    @login_required
    @admin_required
    def admin_sessions():
        sessions = ActiveSession.query.order_by(ActiveSession.last_active.desc()).all()
        return render_template('admin/sessions.html', sessions=sessions)

    @app.route('/admin/sessions/terminate-non-admins', methods=['POST'])
    @login_required
    @admin_required
    def admin_terminate_non_admin_sessions():
        """Revoke all sessions except those belonging to current admin accounts."""
        try:
            admin_ids = db.session.query(DBUser.id).filter(DBUser.is_admin.is_(True))
            count = ActiveSession.query.filter(
                ~ActiveSession.user_id.in_(admin_ids)
            ).delete(synchronize_session=False)
            db.session.commit()
            return jsonify({"message": f"Terminated {count} non-admin sessions. Admin sessions were preserved.",
                            "terminated": count}), 200
        except Exception as exc:
            db.session.rollback()
            log_exception(exc)
            return jsonify({"error": "Failed to terminate sessions"}), 500

    @app.route('/admin/sessions/<int:session_id>/terminate', methods=['POST'])
    @login_required
    @admin_required
    def admin_terminate_session(session_id):
        s = db.session.get(ActiveSession, session_id)
        if not s:
            return jsonify({"error": "Session not found"}), 404
        target_user = s.user_id
        db.session.delete(s)
        db.session.commit()
        log_admin_action(current_user.id, 'terminate_session', target_user, f'Session {session_id} terminated', get_client_ip())
        return jsonify({"message": "Session terminated"}), 200

    @app.route('/admin/sessions/cleanup', methods=['POST'])
    @login_required
    @admin_required
    def admin_cleanup_sessions():
        cutoff = datetime.utcnow() - timedelta(days=workspace.STALE_SESSION_DAYS)
        count = ActiveSession.query.filter(ActiveSession.last_active < cutoff).delete()
        db.session.commit()
        log_admin_action(current_user.id, 'cleanup_sessions', None, f'Cleaned {count} stale sessions', get_client_ip())
        return jsonify({"message": f"Cleaned up {count} stale sessions"}), 200

    # --- Failed Login Tracker ---
    @app.route('/admin/failed-logins')
    @login_required
    @admin_required
    def admin_failed_logins():
        page = request.args.get('page', 1, type=int)
        per_page = 30
        query = FailedLoginAttempt.query.order_by(FailedLoginAttempt.timestamp.desc())
        total = query.count()
        entries = query.offset((page - 1) * per_page).limit(per_page).all()
        total_pages = (total + per_page - 1) // per_page
        # Top offending IPs (last 24h)
        cutoff_24h = datetime.utcnow() - timedelta(hours=24)
        top_ips = db.session.query(
            FailedLoginAttempt.ip_address,
            func.count(FailedLoginAttempt.id).label('count')
        ).filter(FailedLoginAttempt.timestamp >= cutoff_24h).group_by(
            FailedLoginAttempt.ip_address
        ).order_by(func.count(FailedLoginAttempt.id).desc()).limit(10).all()
        return render_template('admin/failed_logins.html',
                               entries=entries, page=page, total_pages=total_pages, total=total, top_ips=top_ips)

    @app.route('/admin/failed-logins/clear', methods=['POST'])
    @login_required
    @admin_required
    def admin_clear_failed_logins():
        count = FailedLoginAttempt.query.delete()
        db.session.commit()
        log_admin_action(current_user.id, 'clear_failed_logins', None, f'Cleared {count} entries', request.remote_addr)
        return jsonify({"message": f"Cleared {count} failed login records"}), 200

    # --- IP Blocklist ---
    @app.route('/admin/ip-blocklist')
    @login_required
    @admin_required
    def admin_ip_blocklist():
        blocked = BlockedIP.query.order_by(BlockedIP.blocked_at.desc()).all()
        return render_template('admin/ip_blocklist.html', blocked=blocked)

    @app.route('/admin/ip-blocklist/add', methods=['POST'])
    @login_required
    @admin_required
    def admin_block_ip():
        ip = request.form.get('ip_address', '').strip()
        reason = request.form.get('reason', '').strip() or 'No reason'
        if not ip:
            return jsonify({"error": "IP address required"}), 400
        ip_obj = parse_ip(ip)
        if not ip_obj:
            return jsonify({"error": "Invalid IP address format"}), 400
        normalized_ip = str(ip_obj)
        requester_ip = get_client_ip()
        if normalized_ip == requester_ip:
            return jsonify({"error": "Cannot block your current IP address"}), 400
        if BlockedIP.query.filter_by(ip_address=normalized_ip).first():
            return jsonify({"error": "IP already blocked"}), 400
        entry = BlockedIP(ip_address=normalized_ip, reason=reason, blocked_by=current_user.id)
        db.session.add(entry)
        db.session.commit()
        log_admin_action(current_user.id, 'block_ip', normalized_ip, reason, requester_ip)
        return jsonify({"message": f"IP {normalized_ip} blocked"}), 200

    @app.route('/admin/ip-blocklist/<int:block_id>/remove', methods=['POST'])
    @login_required
    @admin_required
    def admin_unblock_ip(block_id):
        entry = db.session.get(BlockedIP, block_id)
        if not entry:
            return jsonify({"error": "Entry not found"}), 404
        ip = entry.ip_address
        db.session.delete(entry)
        db.session.commit()
        log_admin_action(current_user.id, 'unblock_ip', ip, 'IP unblocked', get_client_ip())
        return jsonify({"message": f"IP {ip} unblocked"}), 200


    # --- Rate Limit Config ---
    @app.route('/admin/rate-limits')
    @login_required
    @admin_required
    def admin_rate_limits():
        cfg = load_config()
        rl = cfg.get('rate_limits', {})
        return render_template('admin/rate_limits.html',
                               max_requests=rl.get('max_requests', 30),
                               window_seconds=rl.get('window_seconds', 10),
                               admin_multiplier=rl.get('admin_multiplier', 3),
                               login_limit=rl.get('login_limit', '10 per minute'))

    @app.route('/admin/rate-limits/update', methods=['POST'])
    @login_required
    @admin_required
    def admin_update_rate_limits():
        try:
            try:
                max_requests = int(request.form.get('max_requests', 30))
                window_seconds = int(request.form.get('window_seconds', 10))
                admin_multiplier = int(request.form.get('admin_multiplier', 3))
            except (ValueError, TypeError):
                log_exception(source="backend")
                return jsonify({"error": "max_requests, window_seconds, and admin_multiplier must be integers"}), 400
            if max_requests < 1 or window_seconds < 1 or admin_multiplier < 1:
                return jsonify({"error": "Rate limit values must be greater than zero"}), 400

            config_path = os.getenv("SIMCRICKETX_CONFIG_PATH") or os.path.join(basedir, "config", "config.yaml")
            cfg = {}
            if os.path.exists(config_path):
                with open(config_path, "r") as f:
                    cfg = yaml.safe_load(f) or {}
            cfg['rate_limits'] = {
                'max_requests': max_requests,
                'window_seconds': window_seconds,
                'admin_multiplier': admin_multiplier,
                'login_limit': request.form.get('login_limit', '10 per minute')
            }
            with open(config_path, "w") as f:
                yaml.safe_dump(cfg, f, default_flow_style=False)
            log_admin_action(current_user.id, 'update_rate_limits', None, json.dumps(cfg['rate_limits']), request.remote_addr)
            return jsonify({"message": "Rate limits updated (restart required for full effect)"}), 200
        except Exception as e:
            log_exception(e)
            return jsonify({"error": str(e)}), 500

    @app.route('/admin/bot-defense')
    @login_required
    @admin_required
    def admin_bot_defense():
        return render_template('admin/bot_defense.html', settings=bot_defense_settings)

    @app.route('/admin/bot-defense/update', methods=['POST'])
    @login_required
    @admin_required
    def admin_bot_defense_update():
        try:
            updated = {
                "enabled": str(request.form.get("enabled", "false")).lower() in {"1", "true", "yes", "on"},
                "base_difficulty": int(request.form.get("base_difficulty", bot_defense_settings["base_difficulty"])),
                "elevated_difficulty": int(request.form.get("elevated_difficulty", bot_defense_settings["elevated_difficulty"])),
                "high_difficulty": int(request.form.get("high_difficulty", bot_defense_settings["high_difficulty"])),
                "elevated_threshold": int(request.form.get("elevated_threshold", bot_defense_settings["elevated_threshold"])),
                "high_threshold": int(request.form.get("high_threshold", bot_defense_settings["high_threshold"])),
                "window_minutes": int(request.form.get("window_minutes", bot_defense_settings["window_minutes"])),
                "ttl_seconds": int(request.form.get("ttl_seconds", bot_defense_settings["ttl_seconds"])),
                "max_counter": int(request.form.get("max_counter", bot_defense_settings["max_counter"])),
                "max_iterations": int(request.form.get("max_iterations", bot_defense_settings["max_iterations"])),
                "trusted_ip_prefixes": (request.form.get("trusted_ip_prefixes", "") or "").strip(),
            }

            if updated["base_difficulty"] < 1 or updated["elevated_difficulty"] < updated["base_difficulty"] or updated["high_difficulty"] < updated["elevated_difficulty"]:
                return jsonify({"error": "Difficulty levels must be non-decreasing (base <= elevated <= high)"}), 400
            if updated["elevated_threshold"] < 1 or updated["high_threshold"] < updated["elevated_threshold"]:
                return jsonify({"error": "Thresholds must satisfy: 1 <= elevated <= high"}), 400
            if updated["window_minutes"] < 1 or updated["window_minutes"] > 120:
                return jsonify({"error": "Window minutes must be between 1 and 120"}), 400
            if updated["ttl_seconds"] < 30 or updated["ttl_seconds"] > 900:
                return jsonify({"error": "TTL must be between 30 and 900 seconds"}), 400
            if updated["max_counter"] < 10_000 or updated["max_counter"] > 100_000_000:
                return jsonify({"error": "Max counter out of allowed range"}), 400
            if updated["max_iterations"] < 10_000 or updated["max_iterations"] > 5_000_000:
                return jsonify({"error": "Max iterations out of allowed range"}), 400

            config_path = os.getenv("SIMCRICKETX_CONFIG_PATH") or os.path.join(basedir, "config", "config.yaml")
            cfg = {}
            if os.path.exists(config_path):
                with open(config_path, "r") as f:
                    cfg = yaml.safe_load(f) or {}
            cfg["bot_defense"] = updated
            with open(config_path, "w") as f:
                yaml.safe_dump(cfg, f, default_flow_style=False, sort_keys=False)

            bot_defense_settings.update(updated)
            details = json.dumps(updated)
            log_admin_action(current_user.id, "update_bot_defense", None, details, get_client_ip())
            return jsonify({"message": "Bot defense settings updated"}), 200
        except ValueError:
            return jsonify({"error": "All numeric fields must be valid integers"}), 400
        except Exception as e:
            log_exception(e)
            app.logger.error(f"[Admin] Bot defense update error: {e}", exc_info=True)
            return jsonify({"error": "Failed to update bot defense settings"}), 500

    @app.route('/admin/banner')
    @login_required
    @admin_required
    def admin_banner():
        preset_choices = {
            "urgent": "Amber-Red (High Attention)",
            "spotlight": "Blue-Cyan (Announcement)",
            "calm": "Slate-Emerald (Low Noise)",
        }
        position_choices = {
            "top": "Top",
            "bottom": "Bottom",
        }
        banner = AnnouncementBanner.query.first()
        if not banner:
            banner = AnnouncementBanner(
                message="",
                is_enabled=False,
                color_preset="urgent",
                position="bottom",
                version=1,
                updated_by=current_user.id,
            )
            db.session.add(banner)
            db.session.commit()
        else:
            changed = False
            if str(getattr(banner, "color_preset", "") or "").lower() not in preset_choices:
                banner.color_preset = "urgent"
                changed = True
            if str(getattr(banner, "position", "") or "").lower() not in position_choices:
                banner.position = "bottom"
                changed = True
            if changed:
                db.session.commit()
        return render_template(
            'admin/banner.html',
            banner=banner,
            preset_choices=preset_choices,
            position_choices=position_choices,
        )

    @app.route('/admin/banner/update', methods=['POST'])
    @login_required
    @admin_required
    def admin_banner_update():
        try:
            is_enabled = str(request.form.get("is_enabled", "false")).lower() in {"1", "true", "yes", "on"}
            message = str(request.form.get("message", "")).strip()
            color_preset = str(request.form.get("color_preset", "urgent") or "urgent").strip().lower()
            position = str(request.form.get("position", "bottom") or "bottom").strip().lower()
            allowed_presets = {"urgent", "spotlight", "calm"}
            allowed_positions = {"top", "bottom"}

            if is_enabled and not message:
                return jsonify({"error": "Banner text is required when the banner is enabled"}), 400
            if len(message) > 2000:
                return jsonify({"error": "Banner text is too long (max 2000 characters)"}), 400
            if color_preset not in allowed_presets:
                return jsonify({"error": "Invalid color preset selected"}), 400
            if position not in allowed_positions:
                return jsonify({"error": "Invalid position selected"}), 400

            banner = AnnouncementBanner.query.first()
            is_new = banner is None
            old_message = ""
            old_enabled = False
            old_preset = "urgent"
            old_position = "bottom"

            if is_new:
                banner = AnnouncementBanner(
                    message="",
                    is_enabled=False,
                    color_preset="urgent",
                    position="bottom",
                    version=1,
                )
                db.session.add(banner)
            else:
                old_message = str(banner.message or "")
                old_enabled = bool(banner.is_enabled)
                old_preset = str(getattr(banner, "color_preset", "urgent") or "urgent")
                old_position = str(getattr(banner, "position", "bottom") or "bottom")
                if not banner.version or banner.version < 1:
                    banner.version = 1

            # A text change indicates a new announcement, so create a new version.
            if (not is_new) and message != old_message:
                banner.version += 1

            banner.message = message
            banner.is_enabled = is_enabled
            banner.color_preset = color_preset
            banner.position = position
            banner.updated_by = current_user.id
            db.session.commit()

            details = json.dumps({
                "enabled_before": old_enabled,
                "enabled_after": is_enabled,
                "message_changed": message != old_message,
                "preset_before": old_preset,
                "preset_after": color_preset,
                "position_before": old_position,
                "position_after": position,
                "version": banner.version,
            })
            log_admin_action(current_user.id, "update_announcement_banner", None, details, get_client_ip())

            return jsonify({
                "message": "Announcement banner updated",
                "version": banner.version,
                "is_enabled": banner.is_enabled,
                "color_preset": banner.color_preset,
                "position": banner.position,
            }), 200
        except Exception as e:
            log_exception(e)
            db.session.rollback()
            app.logger.error(f"[Admin] Announcement banner update error: {e}", exc_info=True)
            return jsonify({"error": "Failed to update announcement banner"}), 500


    # --- Scheduled Tasks Dashboard ---
    @app.route('/admin/scheduled-tasks')
    @login_required
    @admin_required
    def admin_scheduled_tasks():
        return redirect(url_for('admin_health', tab='tasks'))



    # =========================================================================
    # NEW FEATURES (13 additions)
    # =========================================================================

    # --- 1. Promote / Demote Admin ---
    @app.route('/admin/users/<user_email>/toggle-admin', methods=['POST'])
    @login_required
    @admin_required
    def admin_toggle_admin(user_email):
        """Promote a regular user to admin or demote an admin to user."""
        user = db.session.get(DBUser, user_email)
        if not user:
            return jsonify({"error": "User not found"}), 404
        if user.id == current_user.id:
            return jsonify({"error": "Cannot change your own admin status"}), 400
        user.is_admin = not user.is_admin
        db.session.commit()
        action = 'promote_admin' if user.is_admin else 'demote_admin'
        log_admin_action(current_user.id, action, user_email, f'Admin status set to {user.is_admin}', get_client_ip())
        status = 'promoted to admin' if user.is_admin else 'demoted to user'
        return jsonify({"message": f"{user_email} {status}", "is_admin": user.is_admin}), 200

    # --- 2. Create User (admin only) ---
    @app.route('/admin/users/create', methods=['GET', 'POST'])
    @login_required
    @admin_required
    def admin_create_user():
        """Admin creates a new user account."""
        if request.method == 'GET':
            return render_template('admin/create_user.html')
        email = request.form.get('email', '').strip().lower()
        password = request.form.get('password', '').strip()
        display_name = request.form.get('display_name', '').strip()
        make_admin = request.form.get('make_admin') == '1'
        if not email or not password:
            return jsonify({"error": "Email and password are required"}), 400
        ok = register_user(email, password, display_name or None)
        if not ok:
            return jsonify({"error": "Failed to create user. Email may already be in use or password too weak."}), 400
        from flask import g
        email = getattr(g, "identity_signup_email", email)
        if make_admin:
            new_user = db.session.get(DBUser, email)
            if new_user:
                new_user.is_admin = True
                db.session.commit()
        log_admin_action(current_user.id, 'create_user', email, f'Admin-created user, admin={make_admin}', get_client_ip())
        return jsonify({"message": f"User {email} created successfully"}), 200

    # --- 3a. Export user data as JSON (admin for any user) ---
    @app.route('/admin/users/<user_email>/export')
    @login_required
    @admin_required
    def admin_export_user(user_email):
        """Export a single user's complete data as JSON."""
        user = db.session.get(DBUser, user_email)
        if not user:
            return jsonify({"error": "User not found"}), 404
        data = _build_user_export(user)
        log_admin_action(current_user.id, 'export_user', user_email, 'Full user data exported as JSON', get_client_ip())
        return Response(
            json.dumps(data, indent=2, default=str),
            mimetype='application/json',
            headers={'Content-Disposition': f'attachment; filename=user_{user_email}_export.json'}
        )

    # --- 3b. Self-service data export ---
    @app.route('/export/my-data')
    @login_required
    def export_my_data():
        """Authenticated user exports their own data."""
        user = db.session.get(DBUser, current_user.id)
        if not user:
            return jsonify({"error": "User not found"}), 404
        data = _build_user_export(user)
        return Response(
            json.dumps(data, indent=2, default=str),
            mimetype='application/json',
            headers={'Content-Disposition': f'attachment; filename=my_data_export.json'}
        )

    def _build_user_export(user):
        """Build a complete JSON-serialisable dict of a user's data."""
        teams = DBTeam.query.filter_by(user_id=user.id).all()
        team_data = []
        for t in teams:
            players = DBPlayer.query.filter_by(team_id=t.id).all()
            team_data.append({
                'id': t.id,
                'name': t.name,
                'short_code': t.short_code,
                'home_ground': t.home_ground,
                'created_at': t.created_at.isoformat() if t.created_at else None,
                'players': [{'id': p.id, 'name': p.name, 'role': p.role,
                             'batting_rating': p.batting_rating, 'bowling_rating': p.bowling_rating} for p in players],
            })
        matches = DBMatch.query.filter_by(user_id=user.id).order_by(DBMatch.date.desc()).limit(200).all()
        tournaments = Tournament.query.filter_by(user_id=user.id).all()
        login_hist = LoginHistory.query.filter_by(user_id=user.id).order_by(LoginHistory.timestamp.desc()).limit(100).all()
        return {
            'exported_at': datetime.utcnow().isoformat() + 'Z',
            'user': {
                'email': user.id,
                'display_name': user.display_name,
                'created_at': user.created_at.isoformat() if user.created_at else None,
                'last_login': user.last_login.isoformat() if user.last_login else None,
                'is_admin': user.is_admin,
            },
            'teams': team_data,
            'matches': [{
                'id': m.id, 'date': m.date.isoformat() if m.date else None,
                'result': m.result_description, 'venue': m.venue,
            } for m in matches],
            'tournaments': [{'id': t.id, 'name': t.name, 'status': t.status} for t in tournaments],
            'login_history': [{'timestamp': lh.timestamp.isoformat(), 'ip': lh.ip_address, 'event': lh.event} for lh in login_hist],
        }

    # --- 4. Per-user data wipe (admin only) ---
    @app.route('/admin/users/<user_email>/wipe-data', methods=['POST'])
    @login_required
    @admin_required
    def admin_wipe_user_data(user_email):
        """Delete all teams, players, matches, and tournaments for a user without deleting the account."""
        user = db.session.get(DBUser, user_email)
        if not user:
            return jsonify({"error": "User not found"}), 404
        if user.is_admin:
            return jsonify({"error": "Cannot wipe data for an admin account"}), 400
        try:
            # Delete matches (cascades scorecards/partnerships)
            match_count = DBMatch.query.filter_by(user_id=user_email).delete()
            # Delete tournaments (cascades fixtures/teams/stats)
            tourn_count = Tournament.query.filter_by(user_id=user_email).delete()
            # Their text grounds go with them; every tournament is gone already.
            from database.models import Stadium
            Stadium.query.filter_by(owner_user_id=user_email, kind='legacy').update({'status': 'retired'})
            # Delete teams (cascades players)
            team_count = DBTeam.query.filter_by(user_id=user_email).delete()
            db.session.commit()
            log_admin_action(current_user.id, 'wipe_user_data', user_email,
                             f'Wiped {match_count} matches, {tourn_count} tournaments, {team_count} teams', get_client_ip())
            return jsonify({"message": f"Wiped data for {user_email}: {team_count} teams, {match_count} matches, {tourn_count} tournaments"}), 200
        except Exception as e:
            log_exception(e)
            db.session.rollback()
            app.logger.error(f"[Admin] Wipe data error for {user_email}: {e}", exc_info=True)
            return jsonify({"error": "Failed to wipe data"}), 500

    # --- 6a. Delete team ---
    @app.route('/admin/teams/<int:team_id>/delete', methods=['POST'])
    @login_required
    @admin_required
    def admin_delete_team(team_id):
        """Delete a team and all its profiles/players."""
        team = db.session.get(DBTeam, team_id)
        if not team:
            return jsonify({"error": "Team not found"}), 404
        name = team.name
        owner = team.user_id
        player_ids = [
            pid for (pid,) in db.session.query(DBPlayer.id)
            .filter_by(team_id=team.id)
            .all()
        ]
        if player_ids:
            db.session.query(MatchPartnership).filter(
                (MatchPartnership.batsman1_id.in_(player_ids)) |
                (MatchPartnership.batsman2_id.in_(player_ids))
            ).delete(synchronize_session=False)
        scorecard_filters = [MatchScorecard.team_id == team.id]
        if player_ids:
            scorecard_filters.append(MatchScorecard.player_id.in_(player_ids))
        db.session.query(MatchScorecard).filter(
            or_(*scorecard_filters)
        ).delete(synchronize_session=False)
        # Clear external FK references (matches, fixtures, standings) — none of
        # these FKs to teams.id have ON DELETE cascade, so deletion would fail
        # with an IntegrityError for any team that has been used.
        for col in (DBMatch.home_team_id, DBMatch.away_team_id,
                    DBMatch.winner_team_id, DBMatch.toss_winner_team_id):
            db.session.query(DBMatch).filter(col == team.id).update(
                {col: None}, synchronize_session=False
            )
        db.session.query(TournamentFixture).filter(
            or_(TournamentFixture.home_team_id == team.id,
                TournamentFixture.away_team_id == team.id)
        ).delete(synchronize_session=False)
        db.session.query(TournamentFixture).filter(
            TournamentFixture.winner_team_id == team.id
        ).update({TournamentFixture.winner_team_id: None}, synchronize_session=False)
        db.session.query(TournamentTeam).filter_by(team_id=team.id).delete(
            synchronize_session=False
        )
        # Defensive cleanup for legacy data that may not be profile-linked.
        db.session.query(DBPlayer).filter_by(team_id=team.id).delete(synchronize_session=False)
        db.session.query(DBTeamProfile).filter_by(team_id=team.id).delete(synchronize_session=False)
        from services.legacy_grounds import retire_team_ground
        retire_team_ground(team)
        db.session.delete(team)
        db.session.commit()
        log_admin_action(current_user.id, 'delete_team', f'{name} (id={team_id})', f'Owner: {owner}', get_client_ip())
        return jsonify({"message": f"Team '{name}' deleted"}), 200

    # --- 6b. Delete player ---
    @app.route('/admin/players/<int:player_id>/delete', methods=['POST'])
    @login_required
    @admin_required
    def admin_delete_player(player_id):
        """Delete a single player."""
        player = db.session.get(DBPlayer, player_id)
        if not player:
            return jsonify({"error": "Player not found"}), 404
        name = player.name
        team_id = player.team_id
        db.session.delete(player)
        db.session.commit()
        log_admin_action(current_user.id, 'delete_player', f'{name} (id={player_id})', f'Team id: {team_id}', get_client_ip())
        return jsonify({"message": f"Player '{name}' deleted"}), 200

    # --- 7a. Delete tournament ---
    @app.route('/admin/tournaments/<int:tournament_id>/delete', methods=['POST'])
    @login_required
    @admin_required
    def admin_delete_tournament(tournament_id):
        """Permanently delete a tournament and all its data."""
        tourn = db.session.get(Tournament, tournament_id)
        if not tourn:
            return jsonify({"error": "Tournament not found"}), 404
        name = tourn.name
        owner = tourn.user_id
        try:
            # Null Match.tournament_id refs (no ON DELETE cascade on the FK).
            # Preserves the user's match archive while letting the tournament go.
            db.session.query(DBMatch).filter_by(tournament_id=tournament_id).update(
                {DBMatch.tournament_id: None}, synchronize_session=False
            )
            # Tournament cascades to TournamentTeam and TournamentFixture via
            # relationship cascade on the model.
            db.session.delete(tourn)
            db.session.commit()
        except Exception as e:
            db.session.rollback()
            app.logger.error(f"[Admin] Error deleting tournament {tournament_id}: {e}", exc_info=True)
            return jsonify({"error": f"Could not delete tournament: {type(e).__name__}"}), 500
        log_admin_action(current_user.id, 'delete_tournament', f'{name} (id={tournament_id})', f'Owner: {owner}', get_client_ip())
        return jsonify({"message": f"Tournament '{name}' deleted"}), 200

    # --- 7b. Reset tournament (clear fixtures/results, set back to Active/league stage) ---
    @app.route('/admin/tournaments/<int:tournament_id>/reset', methods=['POST'])
    @login_required
    @admin_required
    def admin_reset_tournament(tournament_id):
        """Reset a tournament: delete all fixtures and reset standings to zero."""
        tourn = db.session.get(Tournament, tournament_id)
        if not tourn:
            return jsonify({"error": "Tournament not found"}), 404
        try:
            TournamentFixture.query.filter_by(tournament_id=tournament_id).delete()
            # Reset team standings
            TournamentTeam.query.filter_by(tournament_id=tournament_id).update({
                'played': 0, 'won': 0, 'lost': 0, 'tied': 0, 'no_result': 0,
                'points': 0, 'runs_scored': 0, 'runs_conceded': 0,
                'overs_faced': '0.0', 'overs_bowled': '0.0', 'net_run_rate': 0.0
            })
            tourn.status = 'Active'
            tourn.current_stage = 'league'
            db.session.commit()
            log_admin_action(current_user.id, 'reset_tournament', tourn.name, 'All fixtures and standings cleared', get_client_ip())
            return jsonify({"message": f"Tournament '{tourn.name}' reset to initial state"}), 200
        except Exception as e:
            log_exception(e)
            db.session.rollback()
            app.logger.error(f"[Admin] Reset tournament error: {e}", exc_info=True)
            return jsonify({"error": "Failed to reset tournament"}), 500

    # --- 8. Real-time dashboard SSE stream ---
    @app.route('/admin/dashboard/stream')
    @login_required
    @admin_required
    def admin_dashboard_stream():
        """Server-Sent Events stream for live dashboard stats.

        Protocol:
          event: stats  — emitted every 10 s with all KPI counters
          event: feed   — emitted every 30 s with recent login rows
          : keep-alive  — SSE comment emitted every 10 s to prevent proxy/nginx
                          from closing idle connections (Nginx default timeout 60 s)
        """
        @stream_with_context
        def generate():
            import time as time_mod

            STATS_INTERVAL = 10       # seconds between stats events
            FEED_EVERY_N  = 3         # emit feed every N stats ticks (= 30 s)
            tick = 0

            while True:
                # --- heartbeat: keeps proxies from closing the connection ---
                yield ": keep-alive\n\n"

                try:
                    # ── core counters ──────────────────────────────────────
                    total_users      = DBUser.query.count()
                    total_teams      = DBTeam.query.count()
                    total_matches    = DBMatch.query.count()
                    total_tournaments = Tournament.query.count()
                    active_sessions  = ActiveSession.query.count()

                    live_matches = MATCH_STORE.metrics()["total"]

                    cutoff_7d = datetime.utcnow() - timedelta(days=7)
                    active_users_7d = (
                        db.session.query(func.count(ActiveSession.user_id.distinct()))
                        .filter(ActiveSession.last_active >= cutoff_7d)
                        .scalar() or 0
                    )

                    db_path = os.path.join(basedir, 'cricket_sim.db')
                    db_size_mb = (
                        round(os.path.getsize(db_path) / (1024 * 1024), 2)
                        if os.path.exists(db_path) else 0
                    )

                    # ── today / recent counters ────────────────────────────
                    today_start   = datetime.utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
                    cutoff_1h     = datetime.utcnow() - timedelta(hours=1)

                    signups_today     = DBUser.query.filter(DBUser.created_at >= today_start).count()
                    matches_today     = DBMatch.query.filter(DBMatch.date >= today_start).count()
                    failed_logins_1h  = FailedLoginAttempt.query.filter(
                        FailedLoginAttempt.timestamp >= cutoff_1h
                    ).count()

                    stats_payload = json.dumps({
                        'total_users':       total_users,
                        'total_teams':       total_teams,
                        'total_matches':     total_matches,
                        'total_tournaments': total_tournaments,
                        'active_sessions':   active_sessions,
                        'live_matches':      live_matches,
                        'active_users_7d':   active_users_7d,
                        'db_size_mb':        db_size_mb,
                        'signups_today':     signups_today,
                        'matches_today':     matches_today,
                        'failed_logins_1h':  failed_logins_1h,
                        'server_ts':         datetime.utcnow().isoformat(),
                    })
                    yield f"event: stats\ndata: {stats_payload}\n\n"

                    # ── feed: recent login rows (every FEED_EVERY_N ticks) ──
                    if tick % FEED_EVERY_N == 0:
                        recent_logins = (
                            db.session.query(DBUser)
                            .filter(DBUser.last_login.isnot(None))
                            .order_by(DBUser.last_login.desc())
                            .limit(5).all()
                        )
                        login_feed = [
                            {'email': u.id, 'ts': u.last_login.isoformat()}
                            for u in recent_logins
                        ]

                        feed_payload = json.dumps({'logins': login_feed})
                        yield f"event: feed\ndata: {feed_payload}\n\n"

                except Exception as e:
                    log_exception(e)
                    app.logger.warning(f"[Admin SSE] Stream error on tick {tick}: {e}")
                    yield "event: stats\ndata: {}\n\n"

                # Keep tests deterministic and avoid hanging teardown on long-lived streams.
                if app.testing:
                    break

                tick += 1
                time_mod.sleep(STATS_INTERVAL)

        return Response(
            generate(),
            mimetype='text/event-stream',
            headers={
                'Cache-Control':    'no-cache',
                'X-Accel-Buffering': 'no',
                'Connection':       'keep-alive',
            },
        )

    # --- 9. IP Whitelist Mode ---
    @app.route('/admin/ip-whitelist')
    @login_required
    @admin_required
    def admin_ip_whitelist():
        """Manage IP whitelist entries."""
        entries = IPWhitelistEntry.query.order_by(IPWhitelistEntry.added_at.desc()).all()
        whitelist_on = bool(get_whitelist_mode())
        return render_template('admin/ip_whitelist.html', entries=entries, whitelist_on=whitelist_on)

    @app.route('/admin/ip-whitelist/toggle', methods=['POST'])
    @login_required
    @admin_required
    def admin_toggle_whitelist_mode():
        """Toggle IP whitelist mode on/off (stored in-process via the getter/setter closure)."""
        import sys
        current_state = bool(get_whitelist_mode())
        new_state = not current_state
        # Update the global in whatever module owns IP_WHITELIST_MODE
        for mod_name in ('app', '__main__'):
            mod = sys.modules.get(mod_name)
            if mod and hasattr(mod, 'IP_WHITELIST_MODE'):
                mod.IP_WHITELIST_MODE = new_state
                break
        state_str = 'enabled' if new_state else 'disabled'
        log_admin_action(current_user.id, 'toggle_ip_whitelist', state_str, f'IP whitelist mode {state_str}', get_client_ip())
        return jsonify({"whitelist_mode": new_state, "message": f"IP whitelist mode {state_str}"}), 200

    @app.route('/admin/ip-whitelist/add', methods=['POST'])
    @login_required
    @admin_required
    def admin_add_whitelist_ip():
        """Add an IP to the whitelist."""
        ip = request.form.get('ip_address', '').strip()
        label = request.form.get('label', '').strip()
        if not ip:
            return jsonify({"error": "IP address required"}), 400
        ip_obj = parse_ip(ip)
        if not ip_obj:
            return jsonify({"error": "Invalid IP address format"}), 400
        normalized = str(ip_obj)
        if IPWhitelistEntry.query.filter_by(ip_address=normalized).first():
            return jsonify({"error": "IP already in whitelist"}), 400
        db.session.add(IPWhitelistEntry(ip_address=normalized, label=label or None, added_by=current_user.id))
        db.session.commit()
        log_admin_action(current_user.id, 'add_whitelist_ip', normalized, label or 'no label', get_client_ip())
        return jsonify({"message": f"IP {normalized} added to whitelist"}), 200

    @app.route('/admin/ip-whitelist/<int:entry_id>/remove', methods=['POST'])
    @login_required
    @admin_required
    def admin_remove_whitelist_ip(entry_id):
        """Remove an IP from the whitelist."""
        entry = db.session.get(IPWhitelistEntry, entry_id)
        if not entry:
            return jsonify({"error": "Entry not found"}), 404
        ip = entry.ip_address
        db.session.delete(entry)
        db.session.commit()
        log_admin_action(current_user.id, 'remove_whitelist_ip', ip, 'Removed from whitelist', get_client_ip())
        return jsonify({"message": f"IP {ip} removed from whitelist"}), 200

    # --- 10. User Login History ---
    @app.route('/admin/users/<user_email>/login-history')
    @login_required
    @admin_required
    def admin_user_login_history(user_email):
        if not db.session.get(DBUser, user_email):
            return render_template('404.html'), 404
        return redirect(url_for('admin_user_detail', user_email=user_email, tab='security'))


    # --- 12a. Per-user analytics (admin view) ---
    @app.route('/admin/users/<user_email>/analytics')
    @login_required
    @admin_required
    def admin_user_analytics(user_email):
        if not db.session.get(DBUser, user_email):
            return render_template('404.html'), 404
        return redirect(url_for('admin_user_detail', user_email=user_email, tab='overview'))

    # --- 12b. Self-service analytics ---
    @app.route('/my-analytics')
    @login_required
    def legacy_my_analytics():
        return redirect(url_for('my_analytics'))

    @app.route('/my-profile')
    @login_required
    def my_analytics():
        """User views their own analytics dashboard."""
        user = db.session.get(DBUser, current_user.id)
        analytics = _build_user_analytics(current_user.id)
        return render_template('my_analytics.html', user=user, analytics=analytics)

    def _build_user_analytics(user_id):
        """Build analytics dict for a user."""
        from database.models import Stadium, CommunityPost, CommunityComment
        teams = DBTeam.query.filter_by(user_id=user_id).order_by(DBTeam.name).all()
        team_ids = [t.id for t in teams]
        total_players = DBPlayer.query.filter(DBPlayer.team_id.in_(team_ids)).count() if team_ids else 0
        total_matches = DBMatch.query.filter_by(user_id=user_id).count()
        total_tournaments = Tournament.query.filter_by(user_id=user_id).count()
        # Win rate
        wins = DBMatch.query.filter(
            DBMatch.user_id == user_id,
            DBMatch.winner_team_id.in_(team_ids)
        ).count() if team_ids else 0
        win_rate = round(wins / total_matches * 100, 1) if total_matches else 0
        # Match format breakdown
        format_counts = db.session.query(DBMatch.match_format, func.count(DBMatch.id)).filter_by(
            user_id=user_id
        ).group_by(DBMatch.match_format).all()
        # Monthly matches (last 6 months)
        six_months_ago = datetime.utcnow() - timedelta(days=180)
        monthly = db.session.query(
            func.strftime('%Y-%m', DBMatch.date).label('month'),
            func.count(DBMatch.id).label('count')
        ).filter(DBMatch.user_id == user_id, DBMatch.date >= six_months_ago).group_by('month').order_by('month').all()
        # Login activity (last 30 logins)
        login_hist = LoginHistory.query.filter_by(user_id=user_id).order_by(
            LoginHistory.timestamp.desc()
        ).limit(30).all()
        career_fields = [('Runs', DBPlayer.total_runs), ('Wickets', DBPlayer.total_wickets),
                         ('Fours', DBPlayer.total_fours), ('Sixes', DBPlayer.total_sixes),
                         ('Fifties', DBPlayer.total_fifties), ('Centuries', DBPlayer.total_centuries)]
        career_values = db.session.query(*[func.coalesce(func.sum(column), 0) for _, column in career_fields]).filter(
            DBPlayer.team_id.in_(team_ids)).one()
        # Top scoring player (by total_runs)
        top_batsman = None
        top_bowler = None
        if team_ids:
            top_batsman = DBPlayer.query.filter(DBPlayer.team_id.in_(team_ids)).order_by(
                DBPlayer.total_runs.desc()
            ).first()
            top_bowler = DBPlayer.query.filter(DBPlayer.team_id.in_(team_ids)).order_by(
                DBPlayer.total_wickets.desc()
            ).first()
        return {
            'player_totals': list(zip([label for label, _ in career_fields], career_values)),
            'teams_count': len(teams),
            'teams': teams[:12],
            'stadiums_count': Stadium.query.filter_by(owner_user_id=user_id, kind='custom', status='active').count(),
            'posts_count': CommunityPost.query.filter_by(author_id=user_id, deleted_at=None).count(),
            'comments_count': CommunityComment.query.filter_by(author_id=user_id, deleted_at=None).count(),
            'recent_matches': DBMatch.query.filter_by(user_id=user_id).order_by(DBMatch.date.desc()).limit(6).all(),
            'outcomes': db.session.query(DBMatch.match_status, func.count(DBMatch.id)).filter(DBMatch.user_id == user_id).group_by(DBMatch.match_status).all(),
            'first_match': db.session.query(func.min(DBMatch.date)).filter(DBMatch.user_id == user_id).scalar(),
            'active_sessions': ActiveSession.query.filter_by(user_id=user_id).filter(ActiveSession.last_active > datetime.utcnow() - timedelta(days=1)).count(),
            'players_count': total_players,
            'matches_count': total_matches,
            'tournaments_count': total_tournaments,
            'wins': wins,
            'win_rate': win_rate,
            'format_breakdown': [{'format': f or 'Unknown', 'count': c} for f, c in format_counts],
            'monthly_matches': [{'month': m, 'count': c} for m, c in monthly],
            'login_history': login_hist,
            'top_batsman': top_batsman,
            'top_bowler': top_bowler,
        }

    # --- 13. Retention Cohorts ---
    @app.route('/admin/retention')
    @login_required
    @admin_required
    def admin_retention():
        """Retention cohort analysis by signup month."""
        # Group users by signup month
        cohorts_raw = db.session.query(
            func.strftime('%Y-%m', DBUser.created_at).label('cohort'),
            func.count(DBUser.id).label('signups')
        ).group_by('cohort').order_by('cohort').all()

        cutoff_30d = datetime.utcnow() - timedelta(days=30)
        cutoff_7d = datetime.utcnow() - timedelta(days=7)

        cohorts = []
        for cohort_month, signups in cohorts_raw:
            if not cohort_month:
                continue
            # Users in this cohort
            cohort_users = db.session.query(DBUser.id).filter(
                func.strftime('%Y-%m', DBUser.created_at) == cohort_month
            ).subquery()
            # Active in last 30 days (had a login in last 30d via login_history)
            active_30d = db.session.query(func.count(LoginHistory.user_id.distinct())).filter(
                LoginHistory.user_id.in_(cohort_users),
                LoginHistory.timestamp >= cutoff_30d,
                LoginHistory.event == 'login'
            ).scalar() or 0
            # Active in last 7 days
            active_7d = db.session.query(func.count(LoginHistory.user_id.distinct())).filter(
                LoginHistory.user_id.in_(cohort_users),
                LoginHistory.timestamp >= cutoff_7d,
                LoginHistory.event == 'login'
            ).scalar() or 0
            # Users who have played at least one match
            played = db.session.query(func.count(DBMatch.user_id.distinct())).filter(
                DBMatch.user_id.in_(cohort_users)
            ).scalar() or 0
            cohorts.append({
                'month': cohort_month,
                'signups': signups,
                'active_30d': active_30d,
                'active_7d': active_7d,
                'played_match': played,
                'retention_30d': round(active_30d / signups * 100, 1) if signups else 0,
                'retention_7d': round(active_7d / signups * 100, 1) if signups else 0,
                'activation_rate': round(played / signups * 100, 1) if signups else 0,
            })

        # Overall stats
        total_users = DBUser.query.count()
        active_users_30d = db.session.query(func.count(LoginHistory.user_id.distinct())).filter(
            LoginHistory.timestamp >= cutoff_30d, LoginHistory.event == 'login'
        ).scalar() or 0

        return render_template('admin/retention.html',
                               cohorts=cohorts,
                               total_users=total_users,
                               active_users_30d=active_users_30d)

    # =========================================================================
    # END NEW FEATURES
    # =========================================================================


    # ── Auth Event Log ─────────────────────────────────────────────────────────

    @app.route('/admin/auth-events', strict_slashes=False)
    @login_required
    @admin_required
    def admin_auth_events():
        """Auth event log — rate-limit hits, email failures, expired tokens."""
        page = request.args.get('page', 1, type=int)
        per_page = 30
        status_filter = request.args.get('status', '')
        type_filter = request.args.get('type', '')

        q = AuthEventLog.query.order_by(AuthEventLog.created_at.desc())
        if status_filter:
            q = q.filter(AuthEventLog.status == status_filter)
        if type_filter:
            q = q.filter(AuthEventLog.event_type == type_filter)

        paginated = q.paginate(page=page, per_page=per_page, error_out=False)

        # Pending counts by type for the summary bar
        pending_counts = {
            row[0]: row[1]
            for row in db.session.query(
                AuthEventLog.event_type, func.count(AuthEventLog.id)
            ).filter(AuthEventLog.status == 'pending').group_by(AuthEventLog.event_type).all()
        }

        return render_template(
            'admin/auth_events.html',
            events=paginated.items,
            page=page,
            total_pages=paginated.pages,
            total=paginated.total,
            status_filter=status_filter,
            type_filter=type_filter,
            pending_counts=pending_counts,
        )

    @app.route('/admin/auth-events/<int:event_id>/update', methods=['POST'])
    @login_required
    @admin_required
    def admin_auth_event_update(event_id):
        """Update status and/or admin notes on an auth event."""
        event = AuthEventLog.query.get_or_404(event_id)
        new_status = request.form.get('status', '').strip()
        notes = request.form.get('admin_notes', '').strip()

        if new_status not in ('pending', 'contacted', 'resolved'):
            return jsonify({'error': 'Invalid status'}), 400

        event.status = new_status
        event.admin_notes = notes or event.admin_notes
        if new_status == 'resolved' and not event.resolved_at:
            event.resolved_at = datetime.utcnow()
            event.resolved_by = current_user.id
        try:
            db.session.commit()
            log_admin_action(current_user.id, 'auth_event_update',
                             target=event.email,
                             details=f"id={event_id} status→{new_status}",
                             ip_address=get_client_ip())
            return jsonify({'ok': True, 'status': new_status})
        except Exception as exc:
            log_exception(exc)
            db.session.rollback()
            app.logger.error(f"[Admin] auth_event_update error: {exc}")
            return jsonify({'error': 'Database error'}), 500

    @app.route('/admin/auth-events/clear-resolved', methods=['POST'])
    @login_required
    @admin_required
    def admin_auth_events_clear_resolved():
        """Bulk-delete all resolved auth event records."""
        try:
            deleted = AuthEventLog.query.filter_by(status='resolved').delete(synchronize_session=False)
            db.session.commit()
            log_admin_action(current_user.id, 'auth_events_clear_resolved',
                             details=f"{deleted} resolved records deleted",
                             ip_address=get_client_ip())
            return jsonify({'ok': True, 'deleted': deleted})
        except Exception as exc:
            log_exception(exc)
            db.session.rollback()
            app.logger.error(f"[Admin] auth_events_clear_resolved error: {exc}")
            return jsonify({'error': 'Database error'}), 500

    @app.route('/admin/auth-events/delete-all', methods=['POST', 'DELETE'])
    @app.route('/admin/auth-events/delete', methods=['POST', 'DELETE'])
    @login_required
    @admin_required
    def admin_auth_events_delete_all():
        """Bulk-delete all auth event records."""
        try:
            deleted = AuthEventLog.query.delete(synchronize_session=False)
            db.session.commit()
            log_admin_action(current_user.id, 'auth_events_delete_all',
                             details=f"{deleted} records deleted",
                             ip_address=get_client_ip())
            return jsonify({'ok': True, 'deleted': int(deleted)})
        except Exception as exc:
            log_exception(exc)
            db.session.rollback()
            app.logger.error(f"[Admin] auth_events_delete_all error: {exc}")
            return jsonify({'error': 'Database error'}), 500

    @app.route('/admin')
    @login_required
    @admin_required
    def admin_root():
        return redirect('/admin/dashboard')
