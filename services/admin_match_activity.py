"""Bounded, read-only account leaderboards over the match archive."""
from datetime import datetime, timedelta

from sqlalchemy import case, func

from database import db
from database.models import Match, User


def match_activity(now=None):
    now = now or datetime.utcnow()
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    week = today - timedelta(days=6)
    # One row per archive, never joined to scorecards or teams (which multiply counts).
    daily = case((Match.date >= today, 1), else_=0)
    weekly = case((Match.date >= week, 1), else_=0)
    base = db.session.query(Match).filter(Match.date <= now)
    totals = base.with_entities(
        func.count(Match.id), func.coalesce(func.sum(daily), 0),
        func.coalesce(func.sum(weekly), 0), func.count(func.distinct(Match.user_id)),
        func.count(func.distinct(case((Match.date >= today, Match.user_id)))),
    ).one()
    counts = base.with_entities(
        Match.user_id.label('user_id'), func.count(Match.id).label('overall'),
        func.sum(daily).label('today'), func.sum(weekly).label('week'),
        func.max(Match.date).label('last_played'),
    ).group_by(Match.user_id).subquery()
    users = db.session.query(
        User.id.label('email'), User.display_name, counts.c.overall,
        counts.c.today, counts.c.week, counts.c.last_played,
    ).join(counts, counts.c.user_id == User.id)

    def leaders(metric):
        rows = users.filter(metric > 0).order_by(metric.desc(), User.id.asc()).limit(50).all()
        result, previous, rank = [], None, 0
        for position, row in enumerate(rows, 1):
            item = dict(row._mapping)
            value = item[metric.key]
            if value != previous:
                rank = position
            previous = value
            item['rank'] = rank
            item['last_played'] = item['last_played'].isoformat() + 'Z'
            result.append(item)
        return result

    formats = base.with_entities(
        func.coalesce(Match.match_format, 'Unknown').label('format'),
        func.count(Match.id).label('overall'), func.sum(daily).label('today'),
    ).group_by(Match.match_format).order_by(func.count(Match.id).desc(), Match.match_format).all()
    return dict(
        generated_at=now.isoformat() + 'Z', date_utc=today.date().isoformat(),
        summary=dict(zip(('matches_overall', 'matches_today', 'matches_7d',
                          'accounts_overall', 'accounts_today'), totals)),
        overall=leaders(counts.c.overall), today=leaders(counts.c.today),
        formats=[dict(row._mapping) for row in formats],
    )
